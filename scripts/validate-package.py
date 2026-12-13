#!/usr/bin/env python3
"""Validate built package metadata and reject unsafe archive member names."""

import re
import subprocess
import sys
import posixpath
from pathlib import Path

NAME = re.compile(r"^[A-Za-z0-9@._+-]+$")


def output(*args):
    return subprocess.run(args, check=True, text=True, capture_output=True).stdout


def main():
    args = sys.argv[2:]
    check_dependencies = bool(args and args[0] == "--check-dependencies")
    if check_dependencies:
        args = args[1:]
    if len(sys.argv) < 3 or not args:
        raise SystemExit("usage: validate-package.py EXPECTED-PKGBASE [--check-dependencies] PACKAGE...")
    expected = sys.argv[1]
    if not NAME.fullmatch(expected) or not expected.endswith("-bin"):
        raise SystemExit("expected pkgbase must end in -bin")
    seen = set()
    for package in map(Path, args):
        info = output("bsdtar", "-xOf", str(package), ".PKGINFO")
        metadata = {}
        for line in info.splitlines():
            key, sep, value = line.partition(" = ")
            if sep:
                metadata.setdefault(key, []).append(value)
        pkgbase = metadata.get("pkgbase", [""])[0]
        name = metadata.get("pkgname", [""])[0]
        arch = metadata.get("arch", [""])[0]
        version = metadata.get("pkgver", [""])[0]
        if (pkgbase != expected or not NAME.fullmatch(name) or not name.endswith("-bin")
                or arch not in {"x86_64", "any"} or not version):
            raise SystemExit(f"invalid metadata in {package.name}: pkgbase={pkgbase!r}, pkgname={name!r}, arch={arch!r}")
        if name in seen:
            raise SystemExit(f"duplicate package name: {name}")
        seen.add(name)
        members = output("bsdtar", "-tf", str(package)).splitlines()
        if not members or any(
            path.startswith("/") or ".." in Path(path.removeprefix("./")).parts for path in members
        ):
            raise SystemExit(f"unsafe archive member path in {package.name}")
        listing = output("bsdtar", "-tvf", str(package)).splitlines()
        for line in listing:
            if " -> " in line:
                member, target = line.rsplit(" -> ", 1)
            elif " link to " in line:
                member, target = line.rsplit(" link to ", 1)
            else:
                continue
            member_path = member.split()[-1].removeprefix("./")
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(member_path), target))
            if target.startswith("/") or resolved == ".." or resolved.startswith("../"):
                raise SystemExit(f"unsafe link target in {package.name}: {target}")
        dependencies = [line.partition(" = ")[2] for line in info.splitlines() if line.startswith("depend = ")]
        if check_dependencies and dependencies:
            subprocess.run(["pacman", "-T", *dependencies], check=True, text=True, capture_output=True)
        subprocess.run(["zstd", "-t", str(package)], check=True, capture_output=True)
        output("pacman", "-Qip", str(package))
    if not seen:
        raise SystemExit("no package artifacts were validated")


if __name__ == "__main__":
    main()
