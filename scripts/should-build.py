#!/usr/bin/env python3
"""Skip a daily build when every output from a recipe is already current."""

import hashlib
import json
import sys
import tomllib
import urllib.error
import urllib.request
import urllib.parse
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def get_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": "personal-arch-repo/1"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2**attempt)


def main():
    pkgbase, base_url, force = sys.argv[1:]
    if force.lower() == "true":
        print("forced build")
        return
    folder = ROOT / "packages" / pkgbase
    data = tomllib.loads((folder / "package.toml").read_text(encoding="utf-8"))
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.name != "package.toml":
            relative = path.relative_to(folder).as_posix()
            digest.update(relative.encode("utf-8") + b"\0" + path.read_bytes())
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/status.json", headers={"User-Agent": "personal-arch-repo/1"}
    )
    try:
        entries = get_json(request.full_url).get("packages", [])
    except urllib.error.HTTPError as error:
        if error.code == 404:
            print("repository has not been published yet")
            return
        raise
    current = [item for item in entries if item.get("pkgbase") == pkgbase]
    expected_hash = digest.hexdigest()
    latest = None
    if data.get("source") == "aur":
        aur_name = current[0]["name"] if current else data["aur_pkgbase"]
        query = urllib.parse.urlencode({"v": "5", "type": "info", "arg[]": aur_name})
        results = get_json(f"https://aur.archlinux.org/rpc/?{query}").get("results", [])
        latest = next((item.get("Version") for item in results if item.get("PackageBase") == pkgbase), None)
    if current and all(item.get("recipe_hash") == expected_hash for item in current) and all(
        latest is None or item.get("version") == latest for item in current
    ):
        print(f"{pkgbase}: recipe is unchanged; skipping")
        raise SystemExit(1)
    print(f"{pkgbase}: recipe changed or has not been published; building")


if __name__ == "__main__":
    main()
