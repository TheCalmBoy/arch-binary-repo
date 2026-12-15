#!/usr/bin/env python3
"""Refresh AUR snapshots for an update PR; this script never sources PKGBUILDs."""

import shutil
import re
import subprocess
import sys
import tempfile
import tomllib
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import repairs  # noqa: E402
from aur_snapshot import (  # noqa: E402
    OWNED_FILES,
    read_lock,
    snapshot_fingerprint,
    unignore,
    write_lock,
)

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "packages"
NAME = re.compile(r"^[A-Za-z0-9@._+-]+$")


def files_below(directory, ignored):
    result = {}
    for path in directory.rglob("*"):
        relative = path.relative_to(directory)
        if ".git" in relative.parts:
            continue
        if path.is_symlink():
            raise SystemExit(f"refusing symlink in AUR snapshot: {relative}")
        if path.is_file() and path.name not in ignored:
            result[relative.as_posix()] = path.read_bytes()
    return result


def main():
    changed = []
    with tempfile.TemporaryDirectory(prefix="aur-updates-") as temporary:
        for folder in sorted(PACKAGES.iterdir()):
            descriptor = folder / "package.toml"
            if not descriptor.is_file():
                continue
            data = tomllib.loads(descriptor.read_text(encoding="utf-8"))
            if data.get("source") != "aur":
                continue
            pkgbase = data["aur_pkgbase"]
            if not isinstance(pkgbase, str) or not NAME.fullmatch(pkgbase) or pkgbase != folder.name:
                raise SystemExit(f"invalid AUR package base in {descriptor.relative_to(ROOT)}")
            checkout = Path(temporary) / pkgbase
            for attempt in range(3):
                try:
                    subprocess.run(
                        ["git", "clone", "--depth", "1", f"https://aur.archlinux.org/{pkgbase}.git", str(checkout)],
                        check=True,
                        stdout=subprocess.DEVNULL,
                    )
                    break
                except subprocess.CalledProcessError:
                    if attempt == 2:
                        raise
                    shutil.rmtree(checkout, ignore_errors=True)
                    time.sleep(2**attempt)
            if (checkout / "package.toml").exists():
                raise SystemExit(f"AUR snapshot contains reserved metadata file package.toml: {pkgbase}")
            # Our own files are not part of the snapshot: keep them out of the
            # comparison and out of the wipe, or every refresh would delete the
            # recipe's reasoning history.
            incoming = files_below(checkout, {".git"})
            fingerprint = snapshot_fingerprint(incoming)
            lock = read_lock(folder)
            if lock is not None and lock == fingerprint:
                # Upstream is unchanged; only make sure our own files survive.
                unignore(folder)
                repairs.apply(folder)
                continue
            # No fingerprint yet (older package): fall back to a byte comparison.
            if lock is None and files_below(folder, set(OWNED_FILES)) == incoming:
                write_lock(folder, fingerprint)
                unignore(folder)
                repairs.apply(folder)
                continue
            for path in folder.iterdir():
                if path.name in OWNED_FILES:
                    continue
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            for name in incoming:
                target = folder / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(checkout / name, target)
            unignore(folder)
            # Repairs are part of the package, so they are re-applied to the
            # fresh snapshot instead of being lost with the old recipe.
            reapplied = repairs.apply(folder)
            if reapplied:
                print(f"{pkgbase}: re-applied {', '.join(reapplied)}", file=sys.stderr)
            write_lock(folder, fingerprint)
            changed.append(pkgbase)
    print("\n".join(changed))


if __name__ == "__main__":
    main()
