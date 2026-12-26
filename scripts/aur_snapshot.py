"""Rules for a package directory that came from an AUR snapshot.

Kept separate because two paths copy those snapshots — the import
(`add-aur-package.py`) and the refresh (`sync-aur.py`) — and both must leave the
repository's own files alone.
"""
import hashlib
import os
import re
import tempfile
from pathlib import Path

OWNED_FILES = ("package.toml", "RATIONALE.md", "repairs.toml", ".snapshot.sha256",
               "overlay")
# Our local file overrides (see repairs.py): overlay/<path> is copied over
# the upstream <path> on every sync.  The directory is ours, never taken
# from or fingerprinted as part of the upstream snapshot; an upstream
# overlay/ of its own is ignored rather than allowed to overwrite ours.
OVERLAY_DIR = "overlay"


def unignore(destination, *names):
    """Make sure our files survive a whitelist `.gitignore` from the snapshot.

    An AUR snapshot often ships `*` plus exclusions for the maintainer's own
    files. Our metadata is then ignored, the commit silently omits it, and the
    catalog job fails later with a message that points at the build instead of
    at the cause.
    """
    explicit = bool(names)
    names = names or OWNED_FILES
    ignore = destination / ".gitignore"
    if ignore.is_symlink():
        raise ValueError("refusing symlinked .gitignore in package directory")
    if not ignore.is_file():
        return
    lines = ignore.read_text(encoding="utf-8").splitlines()
    wanted = []
    for name in names:
        if name == OVERLAY_DIR:
            # Only packages that actually carry an overlay need the
            # whitelist exceptions; adding them everywhere is churn.
            if explicit or (destination / OVERLAY_DIR).is_dir():
                wanted.extend((f"!{OVERLAY_DIR}/", f"!{OVERLAY_DIR}/**"))
        else:
            wanted.append(f"!{name}")
    additions = [line for line in wanted if line not in lines]
    if additions:
        _atomic_write(ignore, ("\n".join(lines + additions) + "\n").encode("utf-8"))


LOCK_NAME = ".snapshot.sha256"

# The two edits the deterministic repair catalogue can make to a recipe
# (repair-build-failure.py). They are normalised out of the fingerprint so a
# locally repaired recipe does not look like an upstream change, while every
# other PKGBUILD/.SRCINFO byte — depends, sources, provides, build fixes
# pushed without a pkgrel bump — does change it.
_REPAIR_TOKENS = {"options": "!lto", "makedepends": "python-setuptools"}


def _canonical_recipe(name, content):
    """Recipe bytes with only the recorded deterministic repairs removed."""
    text = content.decode("utf-8", errors="replace")
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if name == ".SRCINFO":
            field, sep, value = stripped.partition("=")
            if sep and _REPAIR_TOKENS.get(field.strip()) == value.strip():
                continue
        else:
            match = re.fullmatch(r"(options|makedepends)=\(([^)]*)\)\s*(?:#.*)?", stripped)
            if match:
                field, body = match.groups()
                tokens = [token.strip("'\"") for token in body.split()]
                tokens = [token for token in tokens if token != _REPAIR_TOKENS[field]]
                if not tokens:
                    continue
                line = f"{field}=({' '.join(repr(token) for token in tokens)})"
        lines.append(line.rstrip())
    return ("\n".join(lines) + "\n").encode("utf-8")


def _length_prefixed(digest, blob):
    digest.update(len(blob).to_bytes(8, "big"))
    digest.update(blob)


def _canonical_files(files):
    for name in sorted(files):
        if name in OWNED_FILES:  # top-level only: name is the relative path
            continue
        if name.startswith(OVERLAY_DIR + "/"):
            continue  # our override copies, not upstream content
        content = files[name]
        if name in ("PKGBUILD", ".SRCINFO"):
            content = _canonical_recipe(name, content)
        yield name, content


def snapshot_fingerprint(files):
    """Fingerprint everything upstream ships, PKGBUILD included (scheme v2).

    `files` maps snapshot-relative paths to bytes. This repository's own
    top-level files are excluded (an AUR snapshot must never overwrite them,
    so their upstream namesakes are not part of the recipe), and the two
    deterministic repair edits are normalised out of PKGBUILD/.SRCINFO.

    Every field is length-prefixed under a version domain: the v1 stream
    (`name\0content\0` concatenated) let {a: b"x\0b\0y"} collide with
    {a: b"x", b: b"y"}, so an upstream change could fingerprint as
    "unchanged".  Existing v1 locks are recognised once via
    `legacy_snapshot_fingerprint` and rewritten to v2 by sync-aur, so the
    scheme bump does not force a spurious sync of every package.
    """
    entries = list(_canonical_files(files))
    digest = hashlib.sha256()
    digest.update(b"arch-binary/aur-snapshot/v2\0")
    digest.update(len(entries).to_bytes(8, "big"))
    for name, content in entries:
        _length_prefixed(digest, name.encode("utf-8"))
        _length_prefixed(digest, content)
    return digest.hexdigest()


def legacy_snapshot_fingerprint(files):
    """The v1 fingerprint, kept only to recognise/migrate existing locks."""
    digest = hashlib.sha256()
    for name, content in _canonical_files(files):
        digest.update(name.encode("utf-8") + b"\0" + content + b"\0")
    return digest.hexdigest()


def lock_matches(lock, files):
    """(matches, is_legacy): does `lock` fingerprint `files` under v2 or v1?"""
    if not lock:
        return False, False
    if lock == snapshot_fingerprint(files):
        return True, False
    if lock == legacy_snapshot_fingerprint(files):
        return True, True
    return False, False


_LOCK_VALUE = re.compile(r"[0-9a-f]{64}")


def read_lock(folder):
    """The recorded fingerprint, or None when absent/corrupt.

    A corrupt lock degrades to None (sync then re-derives it from the
    local/upstream comparison) instead of crashing or matching by accident.
    """
    path = Path(folder) / LOCK_NAME
    if path.is_symlink() or not path.is_file():
        return None
    try:
        raw = path.read_bytes()[:4096].decode("utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return raw if _LOCK_VALUE.fullmatch(raw) else None


def _atomic_write(path, data):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"refusing to write through symlink: {path}")
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def write_lock(folder, fingerprint):
    if not isinstance(fingerprint, str) or not _LOCK_VALUE.fullmatch(fingerprint):
        raise ValueError(f"invalid snapshot fingerprint: {fingerprint!r}")
    folder = Path(folder)
    if folder.is_symlink():
        raise ValueError(f"refusing symlinked package folder: {folder}")
    _atomic_write(folder / LOCK_NAME, (fingerprint + "\n").encode("utf-8"))
