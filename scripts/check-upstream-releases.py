#!/usr/bin/env python3
"""Open reviewable updates for custom packages pinned to GitHub Releases."""

import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "packages"
NAME = re.compile(r"^[A-Za-z0-9._+-]+$")
SHA256 = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
UPDATE_EVIDENCE = {}


def get_json(url):
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "personal-arch-repo-updater/1",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def get_text(url):
    request = urllib.request.Request(url, headers={"User-Agent": "personal-arch-repo-updater/1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def latest_release(repo, include_prereleases):
    releases = get_json(f"https://api.github.com/repos/{repo}/releases?per_page=30")
    return next(
        (
            release
            for release in releases
            if not release.get("draft") and (include_prereleases or not release.get("prerelease"))
        ),
        None,
    )


def package_version(tag, version_format):
    if version_format == "v-strip":
        if not tag.startswith("v"):
            raise ValueError(f"expected a v-prefixed release tag, got {tag!r}")
        version = tag[1:]
    elif version_format == "v-dash-to-dot":
        if not tag.startswith("v"):
            raise ValueError(f"expected a v-prefixed release tag, got {tag!r}")
        version = tag[1:].replace("-", ".")
    else:
        raise ValueError(f"unsupported release_version_format: {version_format!r}")
    if not NAME.fullmatch(version):
        raise ValueError(f"unsafe version derived from release tag {tag!r}")
    return version


def release_checksum(release, checksum_asset, package_asset):
    assets = {asset["name"]: asset for asset in release.get("assets", [])}
    if package_asset not in assets or checksum_asset not in assets:
        return None
    contents = get_text(assets[checksum_asset]["browser_download_url"])
    for line in contents.splitlines():
        match = SHA256.fullmatch(line)
        if match and match.group(2).strip() == package_asset:
            return match.group(1).lower()
    return None


def replace_one(contents, pattern, replacement, description):
    updated, count = re.subn(pattern, replacement, contents, count=1, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"could not update exactly one {description}")
    return updated


def update_package(folder, data):
    repo = data.get("github_repo")
    release = latest_release(repo, bool(data.get("include_prereleases", False)))
    if release is None:
        return f"{folder.name}: no matching GitHub release found"

    tag = release.get("tag_name", "")
    if not NAME.fullmatch(tag):
        raise ValueError(f"{folder.name}: unsafe release tag {tag!r}")
    version = package_version(tag, data.get("release_version_format", ""))
    if not NAME.fullmatch(version):
        raise ValueError(f"{folder.name}: invalid derived version")

    pkgbuild_path = folder / "PKGBUILD"
    srcinfo_path = folder / ".SRCINFO"
    pkgbuild = pkgbuild_path.read_text(encoding="utf-8")
    current_match = re.search(r"(?m)^pkgver=([^\n]+)$", pkgbuild)
    if not current_match:
        raise ValueError(f"{folder.name}: PKGBUILD has no simple pkgver assignment")
    if current_match.group(1) == version:
        return f"{folder.name}: already at {version}"

    asset_name = data["release_asset"].format(pkgver=version, tag=tag)
    checksum = release_checksum(release, data["checksum_asset"], asset_name)
    if checksum is None:
        return f"{folder.name}: release {tag} lacks {asset_name} or its SHA-256 entry; needs manual review"

    pkgbuild = replace_one(pkgbuild, r"^pkgver=[^\n]+$", f"pkgver={version}", "PKGBUILD pkgver")
    pkgbuild = replace_one(pkgbuild, r"^pkgrel=[^\n]+$", "pkgrel=1", "PKGBUILD pkgrel")
    pkgbuild = replace_one(
        pkgbuild,
        r"^sha256sums=\([^\n]*\)$",
        f"sha256sums=('{checksum}')",
        "PKGBUILD SHA-256",
    )

    source_line = re.search(r"(?m)^source=\(([^\n]*)\)$", pkgbuild)
    if source_line and "$" not in source_line.group(1) and data.get("srcinfo_source"):
        new_source = data["srcinfo_source"].format(pkgver=version, tag=tag)
        pkgbuild = replace_one(
            pkgbuild,
            r"^source=\([^\n]*\)$",
            lambda _: f"source=('{new_source}')",
            "PKGBUILD source",
        )

    tag_variable = data.get("tag_variable")
    if tag_variable:
        prefix = data.get("tag_variable_strip_prefix", "")
        variable_value = tag[len(prefix) :] if prefix and tag.startswith(prefix) else tag
        if prefix and not tag.startswith(prefix):
            raise ValueError(f"{folder.name}: release tag {tag!r} lacks configured prefix {prefix!r}")
        pkgbuild = replace_one(
            pkgbuild,
            rf"^{re.escape(tag_variable)}=.*$",
            f"{tag_variable}='{variable_value}'",
            f"PKGBUILD {tag_variable}",
        )

    srcinfo = srcinfo_path.read_text(encoding="utf-8")
    srcinfo = replace_one(srcinfo, r"^(\s*pkgver\s*=\s*).+$", rf"\g<1>{version}", ".SRCINFO pkgver")
    srcinfo = replace_one(srcinfo, r"^(\s*pkgrel\s*=\s*).+$", r"\g<1>1", ".SRCINFO pkgrel")
    srcinfo = replace_one(srcinfo, r"^(\s*source\s*=\s*).+$", lambda _: "\tsource = " + data["srcinfo_source"].format(pkgver=version, tag=tag), ".SRCINFO source")
    srcinfo = replace_one(srcinfo, r"^(\s*sha256sums\s*=\s*).+$", rf"\g<1>{checksum}", ".SRCINFO SHA-256")

    pkgbuild_path.write_text(pkgbuild, encoding="utf-8")
    srcinfo_path.write_text(srcinfo, encoding="utf-8")
    asset = {item["name"]: item for item in release.get("assets", [])}[asset_name]
    UPDATE_EVIDENCE[folder.name] = {
        "repository": repo,
        "release_tag": tag,
        "release_notes": str(release.get("body", ""))[:7000],
        "asset_name": asset_name,
        "asset_url": asset["browser_download_url"],
        "asset_sha256": checksum,
    }
    return f"{folder.name}: updated to {version} ({tag}), SHA-256 verified from {data['checksum_asset']}"


def main():
    updates = []
    errors = []
    for folder in sorted(PACKAGES.iterdir()):
        if not folder.is_dir() or not (folder / "package.toml").is_file():
            continue
        data = tomllib.loads((folder / "package.toml").read_text(encoding="utf-8"))
        if "github_repo" not in data or "release_asset" not in data:
            continue
        try:
            result = update_package(folder, data)
            print(result)
            if result.startswith(f"{folder.name}: updated to "):
                updates.append(folder.name)
        except (KeyError, OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as error:
            errors.append(f"{folder.name}: {error}")
    summary = "\n".join([*errors, *(f"Updated: {name}" for name in updates)]) or "No upstream updates found."
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary_file:
            summary_file.write("## Upstream release check\n\n" + summary + "\n")
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"changed={'true' if updates else 'false'}\n")
            output.write(f"packages={','.join(updates)}\n")
    if updates:
        Path("updates.json").write_text(json.dumps(UPDATE_EVIDENCE, ensure_ascii=False), encoding="utf-8")
    if errors:
        raise SystemExit("upstream release check needs attention: " + "; ".join(errors))


if __name__ == "__main__":
    main()
