#!/usr/bin/env python3
"""Refresh AUR snapshots for an update PR; this script never sources PKGBUILDs."""

import shutil
import re
import subprocess
import tempfile
import tomllib
import time
from pathlib import Path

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
            current = files_below(folder, {"package.toml"})
            incoming = files_below(checkout, {".git"})
            if current == incoming:
                continue
            for path in folder.iterdir():
                if path.name == "package.toml":
                    continue
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            for name in incoming:
                target = folder / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(checkout / name, target)
            changed.append(pkgbase)
    print("\n".join(changed))


if __name__ == "__main__":
    main()
