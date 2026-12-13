#!/usr/bin/env python3
"""Generate a small static package status dashboard."""

import html
import json
import hashlib
import subprocess
import sys
import tomllib
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def pkginfo(path):
    raw = subprocess.run(["bsdtar", "-xOf", str(path), ".PKGINFO"], check=True, capture_output=True, text=True).stdout
    values = {}
    for line in raw.splitlines():
        key, sep, value = line.partition(" = ")
        if sep:
            values.setdefault(key, []).append(value)
    return {key: items[0] for key, items in values.items() if items}


def latest_aur_version(pkgbase):
    query = urllib.parse.urlencode({"v": "5", "type": "info", "arg[]": pkgbase})
    try:
        with urllib.request.urlopen(f"https://aur.archlinux.org/rpc/?{query}", timeout=10) as response:
            items = json.load(response).get("results", [])
        return items[0].get("Version", "unknown") if items else "not found"
    except Exception:
        return "unavailable"


def main():
    repo_dir = Path(sys.argv[1])
    updated_filenames = {Path(path).name for path in sys.argv[2:]}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    status_path = repo_dir.parent / "status.json"
    try:
        previous = json.loads(status_path.read_text(encoding="utf-8")).get("packages", [])
    except (OSError, ValueError):
        previous = []
    entries = []
    for package in sorted(repo_dir.glob("*.pkg.tar.zst")):
        info = pkginfo(package)
        pkgbase = info.get("pkgbase", "")
        folder = ROOT / "packages" / pkgbase
        source = "custom"
        acquisition = "custom"
        recipe_hash = ""
        descriptor = folder / "package.toml"
        if descriptor.is_file():
            package_data = tomllib.loads(descriptor.read_text(encoding="utf-8"))
            source = package_data.get("source", "custom")
            default_acquisition = "aur-binary" if pkgbase.endswith("-bin") else "aur-source"
            if source != "aur":
                default_acquisition = "custom"
            acquisition = package_data.get("acquisition", default_acquisition)
            digest = hashlib.sha256()
            for path in sorted(folder.rglob("*")):
                if path.is_file() and path.name != "package.toml":
                    relative = path.relative_to(folder).as_posix()
                    digest.update(relative.encode("utf-8") + b"\0" + path.read_bytes())
            recipe_hash = digest.hexdigest()
        upstream = latest_aur_version(info.get("pkgname", pkgbase)) if source == "aur" else "maintained PKGBUILD"
        version = info.get("pkgver", "unknown")
        prior = next((item for item in previous if item.get("name") == info.get("pkgname") and item.get("pkgbase") == pkgbase), {})
        last_published = prior.get("last_published", now)
        if package.name in updated_filenames or prior.get("version") != version or prior.get("recipe_hash") != recipe_hash:
            last_published = now
        entries.append({
            "name": info.get("pkgname", "unknown"),
            "pkgbase": pkgbase,
            "version": version,
            "latest_upstream": upstream,
            "update_available": upstream not in {"unknown", "not found", "unavailable", "maintained PKGBUILD", version},
            "arch": info.get("arch", "unknown"),
            "method": {
                "upstream-binary": "Upstream binary",
                "aur-binary": "AUR binary",
                "aur-source": "AUR source",
                "github-source": "GitHub source",
                "custom": "Maintained PKGBUILD",
            }[acquisition],
            "last_published": last_published,
            "recipe_hash": recipe_hash,
        })
    (repo_dir.parent / "status.json").write_text(json.dumps({"packages": entries}, indent=2) + "\n", encoding="utf-8")
    rows = "\n".join(
        "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
            *(html.escape(str(item[key])) for key in ("name", "version", "latest_upstream", "update_available", "arch", "method", "last_published"))
        )
        for item in entries
    )
    page = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Personal Arch Repository</title>
<style>body{font:16px system-ui;max-width:70rem;margin:3rem auto;padding:0 1rem;color:#202936}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:.65rem;border-bottom:1px solid #ccd3dc}code{background:#eef1f5;padding:.15rem .3rem}</style>
<h1>Personal Arch Repository</h1><p>Packages available for x86_64 pacman clients.</p>
<p>Repository signing key: <a href="repo-key.asc">repo-key.asc</a></p>
<table><thead><tr><th>Package</th><th>Repository version</th><th>Latest upstream</th><th>Update available</th><th>Architecture</th><th>Source</th><th>Last published (UTC)</th></tr></thead><tbody>
""" + rows + """
</tbody></table><p>Machine-readable status: <a href="status.json">status.json</a>.</p></html>
"""
    (repo_dir.parent / "index.html").write_text(page, encoding="utf-8")


if __name__ == "__main__":
    main()
