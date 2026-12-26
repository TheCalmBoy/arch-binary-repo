"""Refresh AUR snapshots for an update PR; this script never sources PKGBUILDs.

Per-package failures are isolated: one bad upstream (missing PKGBUILD,
symlink, broken recorded repair, clone failure) is reported on stderr and
in the exit code, but every other package still syncs and the changed list
is always printed to stdout.  A package folder is replaced by staging the
new tree beside it and renaming, never by deleting the local recipe first:
an upstream snapshot without a PKGBUILD must not silently delete ours.
"""

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import repairs  # noqa: E402
from aur_snapshot import (  # noqa: E402
    OVERLAY_DIR,
    OWNED_FILES,
    legacy_snapshot_fingerprint,
    lock_matches,
    read_lock,
    snapshot_fingerprint,
    unignore,
    write_lock,
)

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "packages"
NAME = re.compile(r"^[a-z0-9][a-z0-9@._+-]*$")


def files_below(directory, ignored=()):
    """Relative path -> bytes for regular files below `directory`.

    Symlinks and non-regular files are refused (a FIFO would hang the
    read; a symlink could point outside the snapshot).  `ignored` names
    are top-level only.
    """
    directory = Path(directory)
    result = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if ".git" in relative.parts:
            continue
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"refusing symlink in AUR snapshot: {relative}")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"refusing non-regular file in AUR snapshot: {relative}")
        if relative.as_posix() in ignored or relative.parts[0] in ignored:
            # Top-level owned names, including everything under overlay/:
            # upstream must never supply or overwrite our local copies.
            continue
        result[relative.as_posix()] = path.read_bytes()
    return result


def _clone(pkgbase, checkout):
    for attempt in range(3):
        try:
            subprocess.run(
                ["git", "clone", "--depth", "1",
                 f"https://aur.archlinux.org/{pkgbase}.git", str(checkout)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, timeout=300,
            )
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            shutil.rmtree(checkout, ignore_errors=True)
            if attempt == 2:
                detail = getattr(error, "stderr", "") or ""
                raise ValueError(
                    f"git clone failed for {pkgbase}: {detail.strip()[-500:]}") from error
            time.sleep(2 ** attempt)


def _replace_folder(folder, checkout, incoming, fingerprint):
    """Stage the new tree beside `folder` and rename it into place.

    Our owned files are carried over, recorded repairs re-applied in the
    staging tree, and the lock written there; only then does the swap
    happen.  Any failure leaves the original folder untouched.
    """
    staging = Path(tempfile.mkdtemp(dir=folder.parent,
                                     prefix=f".sync-staging-{folder.name}-"))
    backup = None
    try:
        for name in incoming:
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(checkout / name, target)  # preserve executable bits
        for name in OWNED_FILES:
            if name == OVERLAY_DIR:
                continue  # a directory; carried below
            owned = folder / name
            if owned.is_symlink():
                raise ValueError(f"refusing symlinked owned file: {name}")
            if owned.is_file():
                shutil.copy2(owned, staging / name)
        overlay = folder / OVERLAY_DIR
        if overlay.is_symlink():
            raise ValueError(f"refusing symlinked {OVERLAY_DIR} directory")
        if overlay.is_dir():
            for path in sorted(overlay.rglob("*")):
                relative = path.relative_to(overlay)
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or not (
                        stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise ValueError(
                        f"refusing non-regular file in {OVERLAY_DIR}: {relative}")
                if stat.S_ISREG(info.st_mode):
                    target = staging / OVERLAY_DIR / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target)
        unignore(staging)
        reapplied = repairs.apply(staging)
        if reapplied:
            print(f"{folder.name}: re-applied {', '.join(reapplied)}", file=sys.stderr)
        write_lock(staging, fingerprint)
        backup = Path(tempfile.mkdtemp(dir=folder.parent,
                                        prefix=f".sync-backup-{folder.name}-"))
        backup.rmdir()
        os.rename(folder, backup)
        try:
            os.rename(staging, folder)
        except BaseException:
            os.rename(backup, folder)
            backup = None
            raise
        staging = None
        shutil.rmtree(backup)
        backup = None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        if backup is not None and backup.exists() and not folder.exists():
            os.rename(backup, folder)


def sync_one(folder, data, temporary):
    """Sync one AUR package; returns True when the recipe changed."""
    if folder.is_symlink():
        raise ValueError(f"refusing symlinked package folder: {folder.name}")
    pkgbase = data.get("aur_pkgbase")
    if not isinstance(pkgbase, str) or not NAME.fullmatch(pkgbase) or pkgbase != folder.name:
        raise ValueError(f"invalid AUR package base in {folder.name}/package.toml")
    checkout = Path(temporary) / pkgbase
    _clone(pkgbase, checkout)
    # Our own metadata names are never taken from upstream: a snapshot
    # shipping RATIONALE.md/repairs.toml/.snapshot.sha256/overlay/ must
    # not overwrite the recorded rationale, repairs, lock, or overlays.
    incoming = files_below(checkout, set(OWNED_FILES))
    if "PKGBUILD" not in incoming or ".SRCINFO" not in incoming:
        # Upstream deleted/renamed the recipe: keep ours and fail loudly
        # for this package instead of deleting the local recipe silently.
        raise ValueError(
            f"upstream snapshot for {pkgbase} is missing PKGBUILD or .SRCINFO; "
            "local recipe kept")
    fingerprint = snapshot_fingerprint(incoming)
    lock = read_lock(folder)
    matches, is_legacy = lock_matches(lock, incoming)
    if matches:
        if is_legacy:
            # One-time v1 -> v2 lock migration; not a recipe change.
            write_lock(folder, fingerprint)
        unignore(folder)
        # A newly recorded repair landing on an unchanged upstream is a
        # real recipe change; reporting False would discard it with the
        # sync PR that never opens.  Already-applied repairs return [].
        return bool(repairs.apply(folder))
    # Local recipe already matches upstream (recorded repairs aside) but
    # the lock is absent/corrupt/legacy: adopt the new lock without a
    # spurious recipe update.
    local = files_below(folder)
    if snapshot_fingerprint(local) == fingerprint or \
            legacy_snapshot_fingerprint(local) == legacy_snapshot_fingerprint(incoming):
        write_lock(folder, fingerprint)
        unignore(folder)
        return bool(repairs.apply(folder))
    _replace_folder(folder, checkout, incoming, fingerprint)
    return True


def main(argv=None):
    requested = list(sys.argv[1:] if argv is None else argv)
    if not requested or (requested != ["--all"] and "--all" in requested):
        print("usage: sync-aur.py --all | PKGBASE [PKGBASE...]", file=sys.stderr)
        return 1
    sync_all = requested == ["--all"]
    if not PACKAGES.is_dir():
        print(f"packages directory missing: {PACKAGES}", file=sys.stderr)
        return 1
    changed, errors, seen = [], [], set()
    with tempfile.TemporaryDirectory(prefix="aur-updates-") as temporary:
        for folder in sorted(PACKAGES.iterdir()):
            if not sync_all and folder.name not in requested:
                continue
            descriptor = folder / "package.toml"
            if folder.is_symlink():
                if not sync_all or descriptor.exists():
                    errors.append(f"{folder.name}: refusing symlinked package folder")
                    seen.add(folder.name)
                continue
            if not folder.is_dir() or not descriptor.is_file():
                continue
            try:
                if descriptor.is_symlink():
                    raise ValueError("refusing symlinked package.toml")
                data = tomllib.loads(descriptor.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("source") != "aur":
                    continue
                seen.add(folder.name)
                if sync_one(folder, data, temporary):
                    changed.append(folder.name)
            except Exception as error:  # isolate: keep syncing the rest
                seen.add(folder.name)
                errors.append(f"{folder.name}: {type(error).__name__}: {error}")
    if not sync_all:
        for name in requested:
            if name not in seen:
                errors.append(f"{name}: not a tracked AUR package")
    # The changed list is the stdout contract and is printed even when
    # some packages failed; failures go to stderr and the exit code.
    if changed:
        print("\n".join(changed))
    for error in errors:
        print(f"::error::sync-aur: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
