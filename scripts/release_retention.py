"""Print release package assets safe to prune, keeping the previous version.

A client whose synced database predates a publish still asks for the old
version's package and signature, so deleting them in the same publish that
replaces the database turns a routine upgrade into a 404. Keeping one
previous version per package lets those clients finish; anything older, and
packages no longer in the repository, are pruned.

Usage: asset names on stdin, current repository package paths as arguments.
"""

import os
import re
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




_PKGNAME = re.compile(r"^(?![a-z0-9@._+-]*\.\.)[a-z0-9][a-z0-9@._+-]*$")
_PKGVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~^]*$")
_PKGREL = re.compile(r"^[0-9][0-9.]*$")
_ARCH = re.compile(r"^[a-z0-9][a-z0-9_]*$")


def parse_package_filename(name):
    if not isinstance(name, str) or "/" in name or "\\" in name:
        return None
    base = name[: -len(".sig")] if name.endswith(".sig") else name
    if not base.endswith(PACKAGE_SUFFIX):
        return None
    parts = base[: -len(PACKAGE_SUFFIX)].split("-")
    if len(parts) < 4:
        return None
    pkgname = "-".join(parts[:-3])
    pkgver, pkgrel, arch = parts[-3], parts[-2], parts[-1]
    if not _PKGNAME.fullmatch(pkgname) or not _PKGVER.fullmatch(pkgver) \
            or not _PKGREL.fullmatch(pkgrel) or not _ARCH.fullmatch(arch):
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


def _epoch(text):
    if not text:
        return 0
    if not text.isascii() or not text.isdigit() or len(text) > 9:
        raise ValueError(f"invalid epoch in version: {text!r}")
    return int(text)


def vercmp(a, b):
    epoch_a, sep_a, rest_a = a.partition(":")
    epoch_b, sep_b, rest_b = b.partition(":")
    if not sep_a:
        epoch_a, rest_a = "0", a
    if not sep_b:
        epoch_b, rest_b = "0", b
    if _epoch(epoch_a) != _epoch(epoch_b):
        return 1 if _epoch(epoch_a) > _epoch(epoch_b) else -1
    # pkgrel is only the part after the last '-' when one exists;
    # "1.0" vs "1.0-1" must not treat the whole string as a pkgrel.
    pkgver_a, dash_a, pkgrel_a = rest_a.rpartition("-")
    pkgver_b, dash_b, pkgrel_b = rest_b.rpartition("-")
    if not dash_a:
        pkgver_a, pkgrel_a = rest_a, ""
    if not dash_b:
        pkgver_b, pkgrel_b = rest_b, ""
    result = _rpmvercmp(pkgver_a, pkgver_b)
    if result or not pkgrel_a or not pkgrel_b:
        return result
    return _rpmvercmp(pkgrel_a, pkgrel_b)


def assets_to_prune(asset_names, current_filenames,
                    known_uninstallable=KNOWN_UNINSTALLABLE,
                    keep_previous=KEEP_PREVIOUS,
                    allow_mass_prune=None):
    """Assets safe to prune.  Fail closed on a partial/garbage current
    list: a truncated catalog must never mass-prune the release.
    ``allow_mass_prune`` (or ARCH_REPO_ALLOW_MASS_PRUNE=1) is the
    explicit escape hatch for a deliberate mass removal; a set of
    pkgnames (the committed packages/.allow-mass-deletion token)
    allows exactly the named removals, so a token-authorised mass
    deletion does not publish successfully and then fail here."""
    if allow_mass_prune is None:
        if os.environ.get("ARCH_REPO_ALLOW_MASS_PRUNE") == "1" \
                or os.environ.get("ARCH_REPO_ALLOW_MASS_DELETION") == "1":
            allow_mass_prune = True
        else:
            allow_mass_prune = mass_deletion_token_names()
    asset_names = list(asset_names)
    # Assets are basenames; a path asset is compared by basename so it
    # can never alias/miss the current package it actually is.
    asset_bases = [Path(name).name for name in asset_names]
    current_names = set()
    current_keys = set()
    current_versions = {}
    for raw in current_filenames:
        name = Path(raw).name
        parsed = parse_package_filename(name)
        if parsed is None or name.endswith(".sig"):
            raise ValueError(
                f"unparseable current package {raw!r}; refusing to prune "
                "against a partial/garbage current list")
        current_names.add(name)
        current_keys.add((parsed[0], parsed[2]))
        current_versions.setdefault((parsed[0], parsed[2]), set()).add(parsed[1])
    if not current_keys and not allow_mass_prune:
        raise ValueError("no current packages given; refusing to prune")

    # Only versions with an actual package asset count as fallbacks;
    # an orphan .sig must not eat the slot (it is pruned below).
    package_assets = {name for name in asset_bases
                      if not name.endswith(".sig")
                      and parse_package_filename(name)}
    versions_by_key = {}
    for name in package_assets:
        pkgname, version, arch = parse_package_filename(name)
        versions_by_key.setdefault((pkgname, arch), set()).add(version)

    asset_keys = set(versions_by_key)
    covered = asset_keys & current_keys
    uncovered_names = {name for name, _arch in asset_keys - current_keys}
    token_allows = allow_mass_prune is True or (
        isinstance(allow_mass_prune, (set, list, tuple))
        and uncovered_names <= set(allow_mass_prune))
    if not current_keys and not token_allows:
        raise ValueError(
            "no current packages given and the mass-deletion token "
            f"does not name {sorted(uncovered_names)}; refusing to prune")
    if not token_allows and len(asset_keys) >= 4 \
            and len(covered) * 2 < len(asset_keys):
        raise ValueError(
            f"current list covers {len(covered)} of {len(asset_keys)} "
            "published package(s); refusing a possible mass prune "
            "(set ARCH_REPO_ALLOW_MASS_PRUNE=1 for a deliberate "
            "mass removal)")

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
        # Deterministic even for equal-vercmp versions (1.01-1 vs
        # 1.1-1): tie-break on the version string, never hash order.
        ordered = sorted(versions - current,
                         key=lambda v: (_VersionKey(v), v), reverse=True)
        for version in ordered:
            if keep <= 0:
                break
            if (pkgname, version) in known_uninstallable:
                continue
            kept.add(version)
            keep -= 1
        kept_versions[key] = kept

    prune = []
    for name, base in zip(asset_names, asset_bases):
        if base in current_names or base.removesuffix(".sig") in current_names:
            continue
        parsed = parse_package_filename(base)
        if parsed is None:
            if base.endswith(PACKAGE_SUFFIX) or base.endswith(PACKAGE_SUFFIX + ".sig"):
                prune.append(name)
            continue
        if base.endswith(".sig") and base[:-len(".sig")] not in package_assets:
            prune.append(name)  # orphan signature: no package to fall back to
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
        return isinstance(other, _VersionKey) \
            and vercmp(self.version, other.version) == 0

    def __hash__(self):
        return hash(self.version)


def mass_deletion_token_names(root=None):
    """Pkgnames named by the committed mass-deletion token, or set()."""
    candidates = []
    env_path = os.environ.get("ARCH_REPO_MASS_DELETION_TOKEN")
    if env_path:
        candidates.append(Path(env_path))
    base = Path(root) if root is not None else Path.cwd()
    candidates += [base / "packages" / ".allow-mass-deletion",
                   Path(__file__).resolve().parent.parent
                   / "packages" / ".allow-mass-deletion"]
    for token in candidates:
        try:
            if token.is_file() and not token.is_symlink():
                return {line.strip() for line in
                        token.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                        and not line.strip().startswith("#")}
        except (OSError, UnicodeDecodeError):
            return set()
    return set()


def main(argv):
    # Zero current packages is the deliberate delete-everything case;
    # assets_to_prune still refuses it without token/env allowance.
    if len(argv) < 1:
        print("usage: release_retention.py [CURRENT_PACKAGE...]",
              file=sys.stderr)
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
