"""Print release package assets safe to prune, keeping the previous version.

A client whose synced database predates a publish still asks for the old
version's package and signature, so deleting them in the same publish that
replaces the database turns a routine upgrade into a 404. Keeping one
previous version per package lets those clients finish; anything older, and
packages no longer in the repository, are pruned.

Usage: asset names on stdin, current repository package paths as arguments.
"""

import sys
from pathlib import Path

PACKAGE_SUFFIX = ".pkg.tar.zst"

# (pkgname, version) pairs that can never be installed, with the reason
# recorded at the entry. Never counted as a retained fallback.
KNOWN_UNINSTALLABLE = {
    # depends on javascriptcoregtk-4.1, a package Arch does not have
    # (webkit2gtk-4.1 provides the library); fixed in 1.2.3-29.
    ("omniroute-rust-gui", "1.2.3-27"),
    ("omniroute-rust-gui", "1.2.3-28"),
}

# Previous installable versions kept per package, beyond the current.
KEEP_PREVIOUS = {
    "omniroute-rust": 2,
    "omniroute-rust-gui": 2,
}
DEFAULT_KEEP_PREVIOUS = 1




def parse_package_filename(name):
    base = name[: -len(".sig")] if name.endswith(".sig") else name
    if not base.endswith(PACKAGE_SUFFIX):
        return None
    parts = base[: -len(PACKAGE_SUFFIX)].split("-")
    if len(parts) < 4:
        return None
    pkgname = "-".join(parts[:-3])
    pkgver, pkgrel, arch = parts[-3], parts[-2], parts[-1]
    if not pkgname or not pkgver or not pkgrel[:1].isdigit() or not arch:
        return None
    return pkgname, f"{pkgver}-{pkgrel}", arch


def _rpmvercmp(a, b):
    if a == b:
        return 0
    while a or b:
        a = a.lstrip("._+~^")
        b = b.lstrip("._+~^")
        if not a or not b:
            break
        if a[0].isdigit():
            segment_a, rest_a = _take(a, str.isdigit)
            segment_b, rest_b = _take(b, str.isdigit)
            if not segment_b:
                return 1
            stripped_a, stripped_b = segment_a.lstrip("0"), segment_b.lstrip("0")
            if len(stripped_a) != len(stripped_b):
                return 1 if len(stripped_a) > len(stripped_b) else -1
            if stripped_a != stripped_b:
                return 1 if stripped_a > stripped_b else -1
        else:
            segment_a, rest_a = _take(a, str.isalpha)
            segment_b, rest_b = _take(b, str.isalpha)
            if not segment_b:
                return -1
            if segment_a != segment_b:
                return 1 if segment_a > segment_b else -1
        a, b = rest_a, rest_b
    if not a and not b:
        return 0
    if not a:
        return 1 if b[0].isalpha() else -1
    return -1 if a[0].isalpha() else 1


def _take(text, predicate):
    end = 0
    while end < len(text) and predicate(text[end]):
        end += 1
    return text[:end], text[end:]


def vercmp(a, b):
    epoch_a, _, rest_a = a.partition(":")
    epoch_b, _, rest_b = b.partition(":")
    if not rest_a:
        epoch_a, rest_a = "0", a
    if not rest_b:
        epoch_b, rest_b = "0", b
    if int(epoch_a or 0) != int(epoch_b or 0):
        return 1 if int(epoch_a or 0) > int(epoch_b or 0) else -1
    pkgver_a, _, pkgrel_a = rest_a.rpartition("-")
    pkgver_b, _, pkgrel_b = rest_b.rpartition("-")
    result = _rpmvercmp(pkgver_a or rest_a, pkgver_b or rest_b)
    if result or not pkgrel_a or not pkgrel_b:
        return result
    return _rpmvercmp(pkgrel_a, pkgrel_b)


def assets_to_prune(asset_names, current_filenames,
                    known_uninstallable=KNOWN_UNINSTALLABLE,
                    keep_previous=KEEP_PREVIOUS):
    current_names = {Path(name).name for name in current_filenames}
    current_keys = set()
    current_versions = {}
    for name in current_names:
        parsed = parse_package_filename(name)
        if parsed:
            current_keys.add((parsed[0], parsed[2]))
            current_versions.setdefault((parsed[0], parsed[2]), set()).add(parsed[1])
    if not current_keys:
        raise ValueError("no current packages given; refusing to prune")

    versions_by_key = {}
    for name in asset_names:
        parsed = parse_package_filename(name)
        if parsed:
            pkgname, version, arch = parsed
            versions_by_key.setdefault((pkgname, arch), set()).add(version)

    kept_versions = {}
    for key, versions in versions_by_key.items():
        if key not in current_keys:
            kept_versions[key] = set()
            continue
        pkgname = key[0]
        current = current_versions.get(key, set())
        # The database current is never pruned, even if it is known
        # uninstallable: synced clients still resolve to it until the
        # publish that supersedes it. It does not count as a fallback.
        kept = set(current)
        keep = keep_previous.get(pkgname, DEFAULT_KEEP_PREVIOUS)
        ordered = sorted(versions - current, key=_VersionKey, reverse=True)
        for version in ordered:
            if keep <= 0:
                break
            if (pkgname, version) in known_uninstallable:
                continue
            kept.add(version)
            keep -= 1
        kept_versions[key] = kept

    prune = []
    for name in asset_names:
        if name in current_names or name.removesuffix(".sig") in current_names:
            continue
        parsed = parse_package_filename(name)
        if parsed is None:
            if name.endswith(PACKAGE_SUFFIX) or name.endswith(PACKAGE_SUFFIX + ".sig"):
                prune.append(name)
            continue
        pkgname, version, arch = parsed
        if version not in kept_versions.get((pkgname, arch), set()):
            prune.append(name)
    return prune


class _VersionKey:
    def __init__(self, version):
        self.version = version

    def __lt__(self, other):
        return vercmp(self.version, other.version) < 0

    def __eq__(self, other):
        return vercmp(self.version, other.version) == 0


def main(argv):
    if len(argv) < 2:
        print("usage: release_retention.py CURRENT_PACKAGE...", file=sys.stderr)
        return 1
    asset_names = [line.strip() for line in sys.stdin if line.strip()]
    try:
        prune = assets_to_prune(asset_names, argv[1:])
    except ValueError as error:
        print(f"release_retention.py: {error}", file=sys.stderr)
        return 1
    for name in prune:
        print(name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
