"""Rules for a package directory that came from an AUR snapshot.

Kept separate because two paths copy those snapshots — the import
(`add-aur-package.py`) and the refresh (`sync-aur.py`) — and both must leave the
repository's own files alone.
"""
import hashlib
import re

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


def snapshot_fingerprint(files):
    """Fingerprint everything upstream ships, PKGBUILD included.

    `files` maps snapshot-relative paths to bytes. This repository's own
    top-level files are excluded (an AUR snapshot must never overwrite them,
    so their upstream namesakes are not part of the recipe), and the two
    deterministic repair edits are normalised out of PKGBUILD/.SRCINFO.
    """
    digest = hashlib.sha256()
    for name in sorted(files):
        if name in OWNED_FILES:
            continue
        content = files[name]
        if name in ("PKGBUILD", ".SRCINFO"):
            content = _canonical_recipe(name, content)
        digest.update(name.encode("utf-8") + b"\0" + content + b"\0")
    return digest.hexdigest()


def read_lock(folder):
    path = folder / LOCK_NAME
    if not path.is_file() or path.is_symlink():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def write_lock(folder, fingerprint):
    (folder / LOCK_NAME).write_text(fingerprint + "\n", encoding="utf-8")
