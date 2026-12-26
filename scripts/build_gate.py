"""Decide whether a package needs a build.

Shared by the catalog job (to avoid creating jobs that would only skip) and by
`should-build.py` (the per-job safety net), so the two can never disagree.

The recipe digest deliberately ignores the files this repository owns rather than
inherits: `package.toml` describes release tracking, and `RATIONALE.md` records
why the recipe looks the way it does. Editing a reason must not force a rebuild.
"""
import hashlib
import re
import sys
import json
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from aur_snapshot import OWNED_FILES as _OWNED  # noqa: E402

OWNED_FILES = set(_OWNED)


def recipe_digest(folder):
    """Hash everything in a package directory that the build actually consumes."""
    folder = Path(folder)
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.name not in OWNED_FILES:
            relative = path.relative_to(folder).as_posix()
            digest.update(relative.encode("utf-8") + b"\0" + path.read_bytes())
    return digest.hexdigest()


def legacy_digest(folder):
    """The digest used before owned files were excluded from the hash.

    Published hashes were written with it, so a package that only differs by the
    new files must not look like a recipe change.
    """
    folder = Path(folder)
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.name != "package.toml":
            relative = path.relative_to(folder).as_posix()
            digest.update(relative.encode("utf-8") + b"\0" + path.read_bytes())
    return digest.hexdigest()


def get_json(url, attempts=3):
    request = urllib.request.Request(url, headers={"User-Agent": "personal-arch-repo/1"})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)
        except Exception:
            if attempt == attempts - 1:
                raise
            time.sleep(2 ** attempt)


def published_entries(base_url):
    """Return the published status entries, or None when nothing is published."""
    if not base_url.strip():
        return None
    url = f"{base_url.rstrip('/')}/status.json"
    try:
        payload = get_json(url)
        return (payload or {}).get("packages", [])
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def latest_aur_version(pkgbase, aur_name):
    query = urllib.parse.urlencode({"v": "5", "type": "info", "arg[]": aur_name})
    payload = get_json(f"https://aur.archlinux.org/rpc/?{query}") or {}
    results = payload.get("results", [])
    return next((item.get("Version") for item in results if item.get("PackageBase") == pkgbase), None)


def needs_build(pkgbase, base_url, force=False, entries=None):
    """Return (needed, reason) for one package."""
    if force:
        return True, "forced"
    folder = ROOT / "packages" / pkgbase
    data = tomllib.loads((folder / "package.toml").read_text(encoding="utf-8"))
    expected = recipe_digest(folder)
    if entries is None:
        entries = published_entries(base_url)
    if entries is None:
        return True, "repository has not been published yet"
    current = [item for item in entries if item.get("pkgbase") == pkgbase]
    if not current:
        return True, "not published yet"
    published = {item.get("recipe_hash") for item in current}
    if expected not in published and legacy_digest(folder) not in published:
        return True, "recipe changed"
    if data.get("source") == "aur":
        aur_name = current[0].get("name") or data.get("aur_pkgbase")
        latest = latest_aur_version(pkgbase, aur_name)
        if latest is not None and not all(item.get("version") == latest for item in current):
            return True, "AUR version changed"
    return False, "unchanged"


# omniroute-rust-gui exact-pins omniroute-rust=$pkgver-$pkgrel, so the
# two recipes are one release unit: same pkgver, pkgrel and source
# commit, always. A one-sided bump would publish a gateway the current
# GUI cannot be installed with (or a GUI pinning a gateway that does
# not exist), so the catalog refuses to build anything until the pair
# matches again.
PAIRED_RECIPES = ("omniroute-rust", "omniroute-rust-gui")


def _recipe_fields(folder):
    text = (folder / "PKGBUILD").read_text(encoding="utf-8")
    fields = {}
    for key in ("pkgver", "pkgrel", "_commit"):
        match = re.search(rf"^{key}=([^\s#]+)", text, re.MULTILINE)
        fields[key] = match.group(1).strip("'\"") if match else ""
    return fields


def paired_recipe_mismatch(root=None):
    """None when the exact-pinned pair matches, else a human reason."""
    root = Path(root) if root is not None else ROOT
    fields = {name: _recipe_fields(root / "packages" / name)
              for name in PAIRED_RECIPES}
    first, second = (fields[name] for name in PAIRED_RECIPES)
    if first == second and all(first.values()):
        return None
    detail = ", ".join(
        f"{name} {f['pkgver']}-{f['pkgrel']} @{f['_commit'][:12] or '?'}"
        for name, f in fields.items())
    return ("exact-pinned pair recipes do not match "
            f"({detail}); bump both to the same pkgver-pkgrel and "
            "source commit in one change")
