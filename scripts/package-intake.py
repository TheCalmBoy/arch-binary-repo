#!/usr/bin/env python3
"""Collect verifiable package intake evidence without executing upstream code."""
import hashlib
import json
import os
import re
import sys
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"^[A-Za-z0-9@._+-]{1,64}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_ASSET_BYTES = 512 * 1024 * 1024


def fields():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    body, result, current, lines = event.get("issue", {}).get("body", ""), {}, None, []
    for line in body.splitlines():
        if line.startswith("### "):
            if current:
                result[current] = "\n".join(lines).strip()
            current, lines = line[4:].strip().lower(), []
        elif current:
            lines.append(line)
    if current:
        result[current] = "\n".join(lines).strip()
    values = {
        "pkgbase": result.get("package name", ""),
        "source_type": result.get("source type", ""),
        "aur_name": result.get("aur package name", ""),
        "github_repo": result.get("github repository", ""),
        "release_asset": result.get("exact release asset filename", ""),
        "purpose": result.get("what should the package install?", ""),
        "notes": result.get("extra packaging notes", ""),
    }
    return {key: "" if value in {"_No response_", "N/A"} else value for key, value in values.items()}


def output(values):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        print(json.dumps(values))
        return
    with open(path, "a", encoding="utf-8") as file:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                raise SystemExit(f"unexpected multiline value: {key}")
            file.write(f"{key}={value}\n")


def get_json(url):
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "arch-binary-repo-intake/1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def get_excerpt(url, limit=12000):
    request = urllib.request.Request(url, headers={"User-Agent": "arch-binary-repo-intake/1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read(limit).decode("utf-8", errors="replace")


def hash_asset(url, expected_size):
    if expected_size < 1 or expected_size > MAX_ASSET_BYTES:
        raise SystemExit("release asset is empty or over the 512 MiB intake limit")
    request = urllib.request.Request(url, headers={"User-Agent": "arch-binary-repo-intake/1"})
    digest, count = hashlib.sha256(), 0
    with urllib.request.urlopen(request, timeout=60) as response:
        while chunk := response.read(1024 * 1024):
            count += len(chunk)
            if count > MAX_ASSET_BYTES:
                raise SystemExit("release asset exceeded the intake size limit")
            digest.update(chunk)
    if count != expected_size:
        raise SystemExit("downloaded asset size did not match GitHub metadata")
    return digest.hexdigest()


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in {"fields", "prepare-github"}:
        raise SystemExit("usage: package-intake.py fields|prepare-github")
    request = fields()
    pkgbase = request["pkgbase"]
    if not NAME.fullmatch(pkgbase):
        raise SystemExit("invalid package name")
    if not pkgbase.endswith("-bin"):
        raise SystemExit("package name must end in -bin")
    if request["source_type"] == "AUR package":
        aur = request["aur_name"] or pkgbase
        if not NAME.fullmatch(aur) or aur != pkgbase:
            raise SystemExit("for AUR intake, package name must equal the AUR package name")
        output({"pkgbase": pkgbase, "source_type": "aur", "aur_name": aur})
        return
    if request["source_type"] != "GitHub release asset":
        raise SystemExit("choose AUR package or GitHub release asset")
    repo, asset_name = request["github_repo"], request["release_asset"]
    if not REPO.fullmatch(repo):
        raise SystemExit("GitHub repository must be owner/repository")
    if not re.fullmatch(r"[A-Za-z0-9._+-]{1,200}", asset_name):
        raise SystemExit("provide the exact release asset filename")
    output({"pkgbase": pkgbase, "source_type": "github", "aur_name": ""})
    if sys.argv[1] == "fields":
        return
    destination = ROOT / "packages" / pkgbase
    if destination.exists():
        raise SystemExit(f"package already exists: {pkgbase}")
    aur_query = urllib.parse.urlencode({"v": "5", "type": "info", "arg[]": pkgbase})
    aur_request = urllib.request.Request(f"https://aur.archlinux.org/rpc/?{aur_query}", headers={"User-Agent": "arch-binary-repo-intake/1"})
    with urllib.request.urlopen(aur_request, timeout=20) as response:
        aur_results = json.load(response).get("results", [])
    aur_reference = any(item.get("PackageBase") == pkgbase for item in aur_results)
    if aur_reference:
        subprocess.run([sys.executable, str(ROOT / "scripts" / "add-aur-package.py"), pkgbase], check=True)
    releases = get_json(f"https://api.github.com/repos/{repo}/releases?per_page=30")
    release = next((item for item in releases if not item.get("draft") and not item.get("prerelease")), None)
    if not release:
        raise SystemExit("no published stable GitHub release found")
    asset = next((item for item in release.get("assets", []) if item.get("name") == asset_name), None)
    if not asset:
        raise SystemExit("exact requested asset is absent from the latest stable release")
    tag = release.get("tag_name", "")
    if not re.fullmatch(r"[A-Za-z0-9@._+-]{1,100}", tag):
        raise SystemExit("latest release tag contains unsupported characters")
    version_format = "v-dash-to-dot" if tag.startswith("v") and "-" in tag[1:] else "v-strip"
    version = tag[1:].replace("-", ".") if version_format == "v-dash-to-dot" else tag[1:] if tag.startswith("v") else tag
    if not NAME.fullmatch(version):
        raise SystemExit("release tag cannot be represented as a safe package version")
    checksum = hash_asset(asset["browser_download_url"], int(asset["size"]))
    checksum_asset = None
    for candidate in ("SHA256SUMS", "SHA256SUMS.txt", "sha256sums.txt", "checksums.txt", "checksums.sha256"):
        manifest_asset = next((item for item in release.get("assets", []) if item.get("name") == candidate), None)
        if not manifest_asset:
            continue
        try:
            manifest = get_excerpt(manifest_asset["browser_download_url"], 128 * 1024)
        except (urllib.error.URLError, TimeoutError):
            continue
        entry = next((re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?" + re.escape(asset_name), line.strip()) for line in manifest.splitlines() if re.fullmatch(r"[0-9a-fA-F]{64}\s+\*?" + re.escape(asset_name), line.strip())), None)
        if entry and entry.group(1).lower() == checksum:
            checksum_asset = candidate
            break
    try:
        readme = get_excerpt(f"https://raw.githubusercontent.com/{repo}/{urllib.parse.quote(tag, safe='')}/README.md", 5000)
    except (urllib.error.URLError, TimeoutError):
        readme = ""
    destination.mkdir(parents=True, exist_ok=aur_reference)
    source = f"{asset_name}::{asset['browser_download_url']}"
    metadata = [f'pkgbase = {json.dumps(pkgbase)}', 'source = "custom"', 'acquisition = "upstream-binary"']
    if checksum_asset:
        asset_pattern = asset_name.replace(tag, "{tag}", 1) if tag in asset_name else asset_name.replace(version, "{pkgver}", 1) if version in asset_name else None
        source_pattern = asset["browser_download_url"].replace(tag, "{tag}", 1) if tag in asset["browser_download_url"] else asset["browser_download_url"].replace(version, "{pkgver}", 1) if version in asset["browser_download_url"] else None
        if asset_pattern and source_pattern and tag.startswith("v"):
            metadata.extend([
                f'github_repo = {json.dumps(repo)}',
                f'release_version_format = {json.dumps(version_format)}',
                f'release_asset = {json.dumps(asset_pattern)}',
                f'checksum_asset = {json.dumps(checksum_asset)}',
                f'srcinfo_source = {json.dumps(asset_pattern + "::" + source_pattern)}',
            ])
    (destination / "package.toml").write_text("\n".join(metadata) + "\n", encoding="utf-8")
    if not aur_reference:
        (destination / "PKGBUILD").write_text(
            f"pkgname='{pkgbase}'\npkgver='{version}'\npkgrel=1\npkgdesc='Candidate package for {pkgbase}'\n"
            f"arch=('x86_64')\nurl='https://github.com/{repo}'\nlicense=('custom')\nsource=('{source}')\n"
            f"sha256sums=('{checksum}')\n\npackage() {{\n  install -d \"$pkgdir/opt/{pkgbase}\"\n"
            f"  bsdtar -xf \"$srcdir/{asset_name}\" -C \"$pkgdir/opt/{pkgbase}\"\n}}\n", encoding="utf-8")
        (destination / ".SRCINFO").write_text(
            f"pkgbase = {pkgbase}\n\tpkgdesc = Candidate package for {pkgbase}\n\tpkgver = {version}\n\tpkgrel = 1\n"
            f"\turl = https://github.com/{repo}\n\tarch = x86_64\n\tlicense = custom\n\tsource = {source}\n"
            f"\tsha256sums = {checksum}\n\npkgname = {pkgbase}\n", encoding="utf-8")
    evidence = {
        "repository": repo, "release_tag": tag, "release_name": str(release.get("name", ""))[:500],
        "release_notes": str(release.get("body", ""))[:5000], "asset_name": asset_name,
        "asset_url": asset["browser_download_url"],
        "asset_size": int(asset["size"]), "asset_sha256": checksum, "readme_excerpt": readme,
        "request_purpose": request["purpose"][:2000], "request_notes": request["notes"][:2000],
        "release_checksum_manifest": checksum_asset or "none found; automatic updates stay disabled",
        "aur_recipe_reference_imported": aur_reference,
    }
    while len(json.dumps(evidence, ensure_ascii=False)) > 15000:
        for key in ("readme_excerpt", "release_notes", "request_notes", "request_purpose"):
            if evidence[key]:
                evidence[key] = evidence[key][: max(0, len(evidence[key]) - 1000)]
                break
        else:
            raise SystemExit("upstream evidence cannot fit the router input limit")
    evidence_path = Path(os.environ.get("INTAKE_EVIDENCE_PATH", "/tmp/package-intake-evidence.json"))
    evidence_path.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
    print(f"Prepared {pkgbase} from {repo} release {tag}; asset SHA-256 verified.")


if __name__ == "__main__":
    main()
