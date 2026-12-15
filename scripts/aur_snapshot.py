#!/usr/bin/env python3
"""Rules for a package directory that came from an AUR snapshot.

Kept separate because two paths copy those snapshots — the import
(`add-aur-package.py`) and the refresh (`sync-aur.py`) — and both must leave the
repository's own files alone.
"""

# Files this repository owns inside a package directory. They are never part of
# an AUR snapshot and must survive a refresh or a whitelist .gitignore.
OWNED_FILES = ("package.toml", "RATIONALE.md")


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
