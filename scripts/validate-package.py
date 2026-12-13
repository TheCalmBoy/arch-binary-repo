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


def dependency_name(value):
    return re.split(r"[<>=]", value, maxsplit=1)[0].strip()


def verify_dependencies(dependencies):
    """Fail on a skipped installable dependency; tolerate dependencies absent from configured repositories."""
    result = subprocess.run(["pacman", "-T", *dependencies], text=True, capture_output=True)
    if result.returncode == 0:
        return
    unsatisfied = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not unsatisfied:
        raise SystemExit(f"could not evaluate declared dependencies: {result.stderr.strip()[:300]}")
    unavailable = []
    for dependency in unsatisfied:
        available = subprocess.run(["pacman", "-Ssq", f"^{re.escape(dependency_name(dependency))}$"], text=True, capture_output=True)
        if available.returncode != 0 or not available.stdout.strip():
            unavailable.append(dependency)
            print(f"::warning::declared dependency is not available in the configured repositories: {dependency}")
    missing = [item for item in unsatisfied if item not in unavailable]
    if missing:
        raise SystemExit("declared dependencies are available but were not installed: " + ", ".join(missing))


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
        installed = {path.removeprefix("./").rstrip("/") for path in members}
        listing = output("bsdtar", "-tvf", str(package)).splitlines()
        for line in listing:
            if " -> " in line:
                member, target = line.rsplit(" -> ", 1)
            elif " link to " in line:
                member, target = line.rsplit(" link to ", 1)
            else:
                continue
            member_path = member.split()[-1].removeprefix("./")
            if target.startswith("/"):
                # Absolute links are acceptable only when they point at a path this package installs.
                if posixpath.normpath(target).lstrip("/") not in installed:
                    raise SystemExit(f"link target leaves the package contents in {package.name}: {member_path} -> {target}")
                print(f"::warning::absolute symlink inside the package: {member_path} -> {target}")
                continue
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(member_path), target))
            if resolved == ".." or resolved.startswith("../"):
                raise SystemExit(f"unsafe link target in {package.name}: {target}")
        dependencies = [line.partition(" = ")[2] for line in info.splitlines() if line.startswith("depend = ")]
        if check_dependencies and dependencies:
            verify_dependencies(dependencies)
        subprocess.run(["zstd", "-t", str(package)], check=True, capture_output=True)
        output("pacman", "-Qip", str(package))
    if not seen:
        raise SystemExit("no package artifacts were validated")


if __name__ == "__main__":
    main()
