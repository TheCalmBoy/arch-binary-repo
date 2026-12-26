"""Decide whether a package needs a build.

Shared by the catalog job (to avoid creating jobs that would only skip) and by
`should-build.py` (the per-job safety net), so the two can never disagree.

The recipe digest deliberately ignores the files this repository owns rather than
inherits: `package.toml` describes release tracking, and `RATIONALE.md` records
why the recipe looks the way it does. Editing a reason must not force a rebuild.
"""
import hashlib
import os
import re
import stat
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


def _length_prefixed(digest, blob):
    digest.update(len(blob).to_bytes(8, "big"))
    digest.update(blob)


def recipe_digest(folder):
    """Hash everything in a package directory that the build actually consumes.

    Scheme v2: length-prefixed fields under a version domain (the v1
    `relative\0content` stream let {a: b"xb\0y"} collide with
    {a: b"x", b: b"y"}), owned-file exclusion only at the package root (a
    payload `sub/repairs.toml` is recipe content, not our metadata), and
    file mode + symlink target hashed.  Published v1/legacy hashes are
    never accepted as "unchanged": needs_build rebuilds once for the
    migration and the publish planner treats a same-version drop whose
    status hash is exactly the v1/legacy digest of the current recipe
    as a status-refresh relabel to v2, so the loop converges in one
    run instead of rebuilding forever against a noop publish.
    """
    folder = Path(folder)
    entries = []
    for path in sorted(folder.rglob("*")):
        relative = path.relative_to(folder).as_posix()
        if "/" not in relative and relative in OWNED_FILES:
            continue
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            entries.append((relative, b"symlink", os.readlink(path).encode("utf-8")))
        elif stat.S_ISREG(info.st_mode):
            entries.append((relative, f"file:{stat.S_IMODE(info.st_mode):o}".encode(),
                            path.read_bytes()))
        elif stat.S_ISDIR(info.st_mode):
            continue
        else:
            raise ValueError(f"recipe contains a non-regular file: {relative}")
    digest = hashlib.sha256()
    digest.update(b"arch-binary/recipe-digest/v2\0")
    digest.update(len(entries).to_bytes(8, "big"))
    for relative, kind, content in entries:
        _length_prefixed(digest, relative.encode("utf-8"))
        _length_prefixed(digest, kind)
        _length_prefixed(digest, content)
    return digest.hexdigest()


def v1_digest(folder):
    """The pre-v2 digest: basename owned-file exclusion, unframed stream.

    Only used to recognise a published hash that is exactly the old
    scheme applied to the current recipe (a scheme migration the
    planner may relabel), never to accept a package as unchanged:
    v1 cannot see payload files named like owned files below the
    root, mode changes, or symlink targets.
    """
    folder = Path(folder)
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_file() and not path.is_symlink() \
                and path.name not in OWNED_FILES:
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
        if path.is_file() and not path.is_symlink() and path.name != "package.toml":
            relative = path.relative_to(folder).as_posix()
            digest.update(relative.encode("utf-8") + b"\0" + path.read_bytes())
    return digest.hexdigest()


def get_json(url, attempts=3):
    request = urllib.request.Request(url, headers={"User-Agent": "personal-arch-repo/1"})
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise ValueError(f"response too large: {url}")
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError:
            raise  # 404 is a definitive answer, not a retryable blip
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
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise
    if not isinstance(payload, dict) or not isinstance(payload.get("packages"), list) \
            or not all(isinstance(item, dict) for item in payload["packages"]):
        raise ValueError(f"malformed published status at {url}")
    return payload["packages"]


def latest_aur_version(pkgbase, aur_name):
    query = urllib.parse.urlencode({"v": "5", "type": "info", "arg[]": aur_name})
    payload = get_json(f"https://aur.archlinux.org/rpc/?{query}") or {}
    results = payload.get("results", []) if isinstance(payload, dict) else []
    if not isinstance(results, list):
        return None
    return next((item.get("Version") for item in results
                 if isinstance(item, dict) and item.get("PackageBase") == pkgbase), None)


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
    if not isinstance(entries, list) or not all(isinstance(i, dict) for i in entries):
        raise ValueError("malformed published status entries")
    current = [item for item in entries if item.get("pkgbase") == pkgbase]
    if not current:
        return True, "not published yet"
    published = {item.get("recipe_hash") for item in current}
    if published != {expected}:
        if len(published) == 1 and published <= {
                v1_digest(folder), legacy_digest(folder)}:
            return True, ("recipe digest scheme migration "
                          "(status relabels to v2 on publish)")
        return True, "recipe changed"
    if data.get("source") == "aur":
        aur_name = current[0].get("name") or data.get("aur_pkgbase")
        if not aur_name:
            return True, "AUR package name unknown; rebuilding to re-derive it"
        latest = latest_aur_version(pkgbase, aur_name)
        if latest is None:
            # A renamed/removed AUR base must not freeze the package as
            # "unchanged" forever; rebuild (and let sync surface it).
            return True, "AUR version unknown (renamed or removed upstream?)"
        # Split members may carry per-pkgname pkgver overrides, so
        # only the member the AUR version describes (the one named
        # like the AUR package, else any member) must match it;
        # requiring every member rebuilt split packages forever.
        named = [item for item in current if item.get("name") == aur_name]
        if named:
            if named[0].get("version") != latest:
                return True, "AUR version changed"
        elif not any(item.get("version") == latest for item in current):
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
