"""Restore the last published repository files before applying a new build.

Fail-closed contract:
- signatures must verify against the *pinned* repo key
  (REPO_GPG_FINGERPRINT, else REPO_GPG_KEY_ID), checked via gpg's
  VALIDSIG status line -- any keyring key is not enough;
- a double 404 (no db, no status) is a first publish only when
  ARCH_REPO_ALLOW_FIRST_PUBLISH=1 asserts it explicitly, otherwise a
  wrong base URL/tag must not silently empty the repository;
- both databases are restored (``.db`` and ``.files``), so repo-add
  updates the real files db instead of resetting it to just the new
  packages;
- package filenames from the db may not collide with each other, with
  signatures, or with the database/status assets.
"""

import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_NAME = re.compile(r"^(?![a-z0-9._+-]*\.\.)[a-z0-9][a-z0-9._+-]*$")
PACKAGE_NAME = re.compile(
    r"^(?![a-z0-9@._+-]*\.\.)[a-z0-9][a-z0-9@._+-]*"
    r"-[A-Za-z0-9][A-Za-z0-9._+~^]*-[0-9][0-9.]*-[a-z0-9][a-z0-9_]*"
    r"\.pkg\.tar\.zst$")
MAX_DB_BYTES = 64 * 1024 * 1024
MAX_PACKAGE_BYTES = 2 * 1024 * 1024 * 1024


def get(url):
    request = urllib.request.Request(url, headers={"User-Agent": "personal-arch-repo/1"})
    for attempt in range(3):
        try:
            return urllib.request.urlopen(request, timeout=60)
        except urllib.error.HTTPError as error:
            if error.code not in {408, 429, 500, 502, 503, 504} or attempt == 2:
                raise
        except urllib.error.URLError:
            if attempt == 2:
                raise
        time.sleep(2**attempt)
    raise RuntimeError("unreachable retry loop")


def fetch(url, limit):
    with get(url) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise SystemExit(f"asset exceeds size limit ({limit} bytes): {url}")
    return data


def pinned_fingerprint(env=None):
    env = os.environ if env is None else env
    pinned = (env.get("REPO_GPG_FINGERPRINT")
              or env.get("REPO_GPG_KEY_ID") or "")
    pinned = re.sub(r"[^0-9A-Fa-f]", "", pinned).upper()
    # Short (8-char) and long (16-char) key IDs are common forms of
    # REPO_GPG_KEY_ID; both are suffixes of the signing fingerprint
    # VALIDSIG reports, so accept them instead of dying on every
    # publish.  Anything shorter is not a key ID at all.
    if len(pinned) < 8:
        raise SystemExit(
            "set REPO_GPG_FINGERPRINT (or REPO_GPG_KEY_ID) to the repo "
            "signing key; refusing to trust any keyring key")
    return pinned


_KEYRING_FINGERPRINTS = {}


def _keyring_fingerprints(pinned):
    """Primary+subkey fingerprints of the pinned key, if listable.

    VALIDSIG names the signing (sub)key, so a pinned primary
    fingerprint is not a suffix of it when signing uses a subkey.
    Listing the pinned key gives every fingerprint that may sign.
    """
    if pinned in _KEYRING_FINGERPRINTS:
        return _KEYRING_FINGERPRINTS[pinned]
    fingerprints = set()
    try:
        result = subprocess.run(
            ["gpg", "--batch", "--with-colons", "--with-fingerprint",
             "--list-keys", pinned],
            check=False, capture_output=True, text=True, timeout=60)
        for line in result.stdout.splitlines():
            fields = line.split(":")
            if fields[0] == "fpr" and len(fields) > 9 and fields[9]:
                fingerprints.add(fields[9].upper())
    except (OSError, subprocess.SubprocessError):
        fingerprints = set()
    _KEYRING_FINGERPRINTS[pinned] = fingerprints
    return fingerprints


def verify_signature(signature, target, pinned):
    """gpg-verify and require VALIDSIG to name the pinned key."""
    result = subprocess.run(
        ["gpg", "--batch", "--status-fd=1", "--verify",
         str(signature), str(target)],
        check=False, capture_output=True, text=True, timeout=120)
    validsig = None
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "[GNUPG:]" and parts[1] == "VALIDSIG":
            validsig = re.sub(r"[^0-9A-Fa-f]", "", parts[2]).upper()
    if result.returncode != 0 or validsig is None:
        raise SystemExit(f"signature verification failed for {target}")
    if not validsig.endswith(pinned) \
            and validsig not in _keyring_fingerprints(pinned):
        raise SystemExit(
            f"signature for {target} is from key {validsig}, not the "
            f"pinned repo key {pinned}; refusing to restore")


def validate_filenames(filenames, repo_name):
    """Reject duplicate/reserved/colliding db filenames. Returns list."""
    seen = set()
    reserved_prefixes = (f"{repo_name}.db", f"{repo_name}.files")
    for filename in filenames:
        if filename in seen:
            raise SystemExit(
                f"duplicate package filename in previous repository "
                f"database: {filename}")
        seen.add(filename)
        if ("/" in filename or "\\" in filename
                or filename.startswith(".") or ".." in filename
                or filename.endswith(".sig")
                or filename == "status.json"
                or filename.startswith(reserved_prefixes)
                or not PACKAGE_NAME.fullmatch(filename)):
            raise SystemExit(
                f"invalid package filename in previous repository "
                f"database: {filename}")
        if f"{filename}.sig" in seen:
            raise SystemExit(
                f"package filename collides with a signature: {filename}")
    return list(filenames)


def _write(path, data):
    if path.is_symlink():
        raise SystemExit(f"refusing to write through symlink: {path}")
    path.write_bytes(data)


def main(argv=None, env=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    if len(argv) != 3:
        raise SystemExit("usage: restore-previous.py BASE_URL REPO_NAME OUTPUT_DIR")
    base_url, repo_name, output_dir = argv
    if not REPO_NAME.fullmatch(repo_name):
        raise SystemExit(f"invalid repository name: {repo_name!r}")
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme != "https" and not (
            parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "localhost", "::1"}):
        raise SystemExit(f"base URL must be https: {base_url!r}")
    pinned = pinned_fingerprint(env)
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    encoded_name = urllib.parse.quote(repo_name, safe="")
    base_url = base_url.rstrip("/")
    db_name = f"{repo_name}.db.tar.zst"
    db_path = destination / db_name
    try:
        db_data = fetch(f"{base_url}/{encoded_name}.db.tar.zst", MAX_DB_BYTES)
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        try:
            fetch(f"{base_url}/status.json", MAX_DB_BYTES)
            raise SystemExit("repository status exists but its database is missing; refusing to publish over incomplete state")
        except urllib.error.HTTPError as status_error:
            if status_error.code != 404:
                raise
        if env.get("ARCH_REPO_ALLOW_FIRST_PUBLISH") != "1":
            raise SystemExit(
                "no previous repository state at "
                f"{base_url} (database and status both 404); refusing "
                "to treat this as a first publish -- check the base "
                "URL/tag, or set ARCH_REPO_ALLOW_FIRST_PUBLISH=1 for a "
                "genuine first publish")
        stale = [path.name for path in destination.iterdir()
                 if path.name.endswith((".pkg.tar.zst", ".db.tar.zst",
                                        ".files.tar.zst"))]
        if stale:
            raise SystemExit(
                f"first publish asserted but {destination} already "
                f"contains repository files {sorted(stale)}; refusing "
                "to mix stale state into a fresh repository")
        status_path = destination.parent / "status.json"
        if status_path.is_file() or status_path.is_symlink():
            status_path.unlink()  # stale status must not disarm/arm guards
        print("No previous repository state found; creating the first version.")
        return 0
    _write(db_path, db_data)
    _write(destination / f"{db_name}.sig",
           fetch(f"{base_url}/{encoded_name}.db.tar.zst.sig", MAX_DB_BYTES))
    verify_signature(destination / f"{db_name}.sig", db_path, pinned)
    # Files database: published as <repo>.files (+.sig); restore it as
    # both .files and .files.tar.zst so repo-add/repo-remove update
    # the real files db instead of resetting it.  Missing = incomplete
    # published state, fail closed like a missing db.
    try:
        files_data = fetch(f"{base_url}/{encoded_name}.files", MAX_DB_BYTES)
        files_sig = fetch(f"{base_url}/{encoded_name}.files.sig", MAX_DB_BYTES)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise SystemExit(
                "repository database exists but its files database is "
                "missing; refusing to publish over incomplete state "
                "(publishing would reset myrepo.files)")
        raise
    _write(destination / f"{repo_name}.files.tar.zst", files_data)
    _write(destination / f"{repo_name}.files.tar.zst.sig", files_sig)
    verify_signature(destination / f"{repo_name}.files.tar.zst.sig",
                     destination / f"{repo_name}.files.tar.zst", pinned)
    _write(destination / f"{repo_name}.files", files_data)
    _write(destination / f"{repo_name}.files.sig", files_sig)
    _write(destination / f"{repo_name}.db", db_data)
    _write(destination / f"{repo_name}.db.sig",
           (destination / f"{db_name}.sig").read_bytes())
    listing = subprocess.run(["bsdtar", "-xOf", str(db_path)], check=True,
                             capture_output=True, text=True,
                             timeout=120).stdout
    filenames = validate_filenames(
        re.findall(r"(?m)^%FILENAME%\n([^\n]+)$", listing), repo_name)
    for filename in sorted(filenames):
        package = destination / filename
        signature = destination / f"{filename}.sig"
        _write(package, fetch(
            f"{base_url}/{urllib.parse.quote(filename, safe='')}",
            MAX_PACKAGE_BYTES))
        _write(signature, fetch(
            f"{base_url}/{urllib.parse.quote(filename + '.sig', safe='')}",
            MAX_DB_BYTES))
        verify_signature(signature, package, pinned)
    status_path = destination.parent / "status.json"
    try:
        _write(status_path, fetch(f"{base_url}/status.json", MAX_DB_BYTES))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise SystemExit(
                "repository database exists but its status is missing; "
                "refusing to publish over incomplete state")
        raise
    print(f"Restored {len(filenames)} verified packages from the live repository.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
