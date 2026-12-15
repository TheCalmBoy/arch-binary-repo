#!/usr/bin/env python3
"""Rules for a package directory that came from an AUR snapshot.

Kept separate because two paths copy those snapshots — the import
(`add-aur-package.py`) and the refresh (`sync-aur.py`) — and both must leave the
repository's own files alone.
"""
import hashlib
import re

# Files this repository owns inside a package directory. They are never part of
# an AUR snapshot and must survive a refresh or a whitelist .gitignore.
OWNED_FILES = ("package.toml", "RATIONALE.md", "repairs.toml", ".snapshot.sha256")


def unignore(destination, *names):
    """Make sure our files survive a whitelist `.gitignore` from the snapshot.

    An AUR snapshot often ships `*` plus exclusions for the maintainer's own
    files. Our metadata is then ignored, the commit silently omits it, and the
    catalog job fails later with a message that points at the build instead of
    at the cause.
    """
    names = names or OWNED_FILES
    ignore = destination / ".gitignore"
    if not ignore.is_file() or ignore.is_symlink():
        return
    lines = ignore.read_text(encoding="utf-8").splitlines()
    additions = [f"!{name}" for name in names if f"!{name}" not in lines]
    if additions:
        ignore.write_text("\n".join(lines + additions) + "\n", encoding="utf-8")


LOCK_NAME = ".snapshot.sha256"
VERSION_FIELD = re.compile(r"(?m)^pkg(?:ver|rel)=([^\s#]+)")

# A repaired PKGBUILD never matches the pristine snapshot, so change detection
# cannot compare those two files directly. The fingerprint covers the version
# fields plus every auxiliary file (patches, install scripts) instead.
FINGERPRINT_SKIP = {"PKGBUILD", ".SRCINFO"}


def snapshot_fingerprint(files):
    """Fingerprint what upstream ships, ignoring files we may have edited."""
    digest = hashlib.sha256()
    pkgbuild = files.get("PKGBUILD") or b""
    for field in VERSION_FIELD.findall(pkgbuild.decode("utf-8", errors="replace")):
        digest.update(field.encode("utf-8") + b"\0")
    for name in sorted(files):
        if name in FINGERPRINT_SKIP:
            continue
        digest.update(name.encode("utf-8") + b"\0" + files[name] + b"\0")
    return digest.hexdigest()


def read_lock(folder):
    path = folder / LOCK_NAME
    if not path.is_file() or path.is_symlink():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def write_lock(folder, fingerprint):
    (folder / LOCK_NAME).write_text(fingerprint + "\n", encoding="utf-8")
