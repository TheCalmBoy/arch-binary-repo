"""Check the live published repository status for one package.

"Done" means the signed repository database/status actually lists the
package, not that a recipe exists or an old release asset lingers.
Prints the published version and exits 0 when present (and, with
--expect-version, only when the published version is exactly that),
exits 1 when absent or at a different version, exits 2 when the
status/database cannot be read or is malformed.  Fetches are
cache-busted so a stale CDN copy can neither false-pass nor
false-fail, and the signed database (``<repo>.db.tar.zst`` + ``.sig``)
must be present alongside the unsigned status.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_BASE = ("https://github.com/TheCalmBoy/arch-binary-repo/releases/"
                "download/repository")
MAX_STATUS_BYTES = 16 * 1024 * 1024
MAX_DB_BYTES = 64 * 1024 * 1024


def find_packages(status, pkgbase):
    """All published entries for pkgbase (split members), or [].

    A split pkgbase legitimately has one status entry per pkgname;
    only a repeated (name, arch) identity is malformed.  Raises
    ValueError on malformed status shape (callers treat that as
    "cannot read", exit 2 -- never as "absent" or "present").
    """
    if not isinstance(status, dict):
        raise ValueError(f"status is {type(status).__name__}, not an object")
    packages = status.get("packages")
    if isinstance(packages, dict):
        packages = list(packages.values())
    if not isinstance(packages, list):
        raise ValueError("status packages is not a list")
    found, seen = [], set()
    for entry in packages:
        if not isinstance(entry, dict):
            raise ValueError(f"status entry is not an object: {entry!r}")
        if entry.get("pkgbase") == pkgbase:
            identity = (entry.get("name"), entry.get("arch"))
            if identity in seen:
                raise ValueError(
                    f"duplicate status entries for {pkgbase} {identity}")
            seen.add(identity)
            found.append(entry)
    return sorted(found, key=lambda e: (str(e.get("name")),
                                         str(e.get("arch"))))


def find_package(status, pkgbase):
    """First published entry for pkgbase, or None (split-safe)."""
    found = find_packages(status, pkgbase)
    return found[0] if found else None


def _cache_bust():
    return os.environ.get("GITHUB_RUN_ID") or str(time.time_ns())


def _fetch(base, name, limit):
    url = f"{base}/{urllib.parse.quote(name, safe='')}?verify={_cache_bust()}"
    request = urllib.request.Request(
        url, headers={"User-Agent": "arch-binary-repo-verify/1",
                      "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{name} exceeds size limit ({limit} bytes)")
    return data


def _base(base_url=None):
    base = (base_url or os.environ.get("REPO_BASE_URL") or DEFAULT_BASE).rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme != "https" and not (
            parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "localhost", "::1"}):
        raise ValueError(f"base URL must be https: {base!r}")
    return base


def fetch_status(base_url=None):
    return json.loads(_fetch(_base(base_url), "status.json",
                             MAX_STATUS_BYTES).decode("utf-8"))


def check_signed_db(base_url=None, repo_name=None, entry=None):
    """Require the signed db assets; cross-check the entry if possible.

    Presence of a non-empty ``<repo>.db.tar.zst`` and its ``.sig`` is
    always required.  When bsdtar is available the db is also parsed
    and must list a file for the entry's name+version; without
    bsdtar (plain ubuntu runner) presence is the check, as before
    this script only read unsigned status at all.
    """
    base = _base(base_url)
    repo = repo_name or os.environ.get("REPO_NAME") or "myrepo"
    db = _fetch(base, f"{repo}.db.tar.zst", MAX_DB_BYTES)
    sig = _fetch(base, f"{repo}.db.tar.zst.sig", MAX_DB_BYTES)
    if not db or not sig:
        raise ValueError("signed repository database or its signature is empty")
    if entry is not None and shutil.which("bsdtar"):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / f"{repo}.db.tar.zst"
            db_path.write_bytes(db)
            listing = subprocess.run(
                ["bsdtar", "-xOf", str(db_path)], check=True,
                capture_output=True, text=True, timeout=60).stdout
        filenames = [line for line in listing.splitlines()
                     if line.endswith(".pkg.tar.zst")]
        name, version = entry.get("name"), entry.get("version")
        bare = str(version).split(":", 1)[-1]
        if name and not any(f.startswith(f"{name}-{bare}-")
                            for f in filenames):
            raise ValueError(
                f"signed database does not list {name} {version}; "
                "status and signed db disagree")
    return True


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    expect_version = None
    base_url = None
    repo_name = None
    positional = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("--expect-version", "--base-url", "--repo-name"):
            if index + 1 >= len(argv):
                print(f"usage: verify-published.py PKGBASE "
                      f"[--expect-version VERSION] [--base-url URL] "
                      f"[--repo-name NAME]", file=sys.stderr)
                return 2
            value = argv[index + 1]
            if arg == "--expect-version":
                expect_version = value
            elif arg == "--base-url":
                base_url = value
            else:
                repo_name = value
            index += 2
        elif arg.startswith("--expect-version="):
            expect_version = arg.split("=", 1)[1]
            index += 1
        elif arg.startswith("-"):
            print(f"unknown option: {arg}", file=sys.stderr)
            return 2
        else:
            positional.append(arg)
            index += 1
    if len(positional) != 1 or not positional[0].strip():
        print("usage: verify-published.py PKGBASE "
              "[--expect-version VERSION] [--base-url URL] "
              "[--repo-name NAME]", file=sys.stderr)
        return 2
    pkgbase = positional[0].strip()
    expect_version = expect_version or os.environ.get("EXPECTED_VERSION")
    try:
        status = fetch_status(base_url)
        entries = find_packages(status, pkgbase)
        entry = entries[0] if entries else None
    except (urllib.error.URLError, ValueError, TimeoutError) as error:
        print(f"could not read live repository status: {error}", file=sys.stderr)
        return 2
    if entry is None:
        print(f"{pkgbase} is not in the live repository status", file=sys.stderr)
        return 1
    versions = [item.get("version") for item in entries]
    if not all(isinstance(v, str) and v for v in versions):
        print(f"{pkgbase} status entry has no version", file=sys.stderr)
        return 2
    version = versions[0]
    # Split members may carry per-pkgname version overrides; the
    # expected (pkgbase) version must be among the published members.
    if expect_version and expect_version not in versions:
        print(f"{pkgbase} published version(s) {versions} != expected "
              f"{expect_version}", file=sys.stderr)
        return 1
    if expect_version:
        version = expect_version
    try:
        for item in entries:
            check_signed_db(base_url, repo_name, item)
    except (urllib.error.URLError, ValueError, TimeoutError,
            subprocess.SubprocessError, OSError) as error:
        print(f"signed repository database check failed: {error}",
              file=sys.stderr)
        return 2
    print(version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
