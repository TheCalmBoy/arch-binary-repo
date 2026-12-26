"""Validate built package metadata and reject unsafe archive member names.

Hard checks stop the build: package identity bound to the git catalog
(`packages/<pkgbase>/.SRCINFO` pkgname/version/arch, declared
provides/conflicts/replaces and depends/optdepends/groups/backup),
archive member safety (no duplicate or non-canonical root members, no
root-level payload, no merged-usr top-level dirs, no credential files),
setuid/setgid and world-writable members, undeclared install scriptlets,
symlink escapes, ELF architecture (unreadable or cap-skipped entry
points fail closed), zstd integrity, `pacman -Qip`, and declared
dependency resolution against the configured repositories (a dependency
pacman cannot resolve makes the package uninstallable, however cleanly it
built).  Advisory checks only print `::warning::` lines: package metadata
hygiene, missing shared libraries, desktop entries, license files and
namcap findings.
"""

import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

NAME = re.compile(r"^[A-Za-z0-9@._+-]+$")
ELF_MAGIC = b"\x7fELF"
# Full-member retention (for readelf DT_NEEDED) is bounded, but the
# architecture gate only needs the 64-byte ELF header: entry points
# beyond the full-retention caps are header-inspected, never skipped,
# so a legit -bin with many helpers or one huge usr/bin binary is
# not refused for its size.  Only an entry point beyond the header
# cap (or with an unreadable header) fails closed as uninspected.
MAX_ELF_INSPECTIONS = 512
MAX_ELF_HEADER_INSPECTIONS = 16384
MAX_ELF_BYTES = 64 * 1024 * 1024
MAX_ELF_TOTAL_BYTES = 512 * 1024 * 1024
ELF_HEADER_BYTES = 64
MAX_DESKTOP_BYTES = 1024 * 1024
MAX_ADVISORY_LINES = 20
MAX_NAMCAP_LINES = 20
ARCH_MACHINES = {"x86_64": "X86-64"}
ICON_ROOTS = ("usr/share/icons/", "usr/share/pixmaps/")
LICENSE_ROOT = "usr/share/licenses/"
APPLICATIONS_ROOT = "usr/share/applications/"
PACMAN_DATABASE_PROBE = "libc.so.6"

_warned_tools = set()


def output(*args):
    return subprocess.run(args, check=True, text=True, capture_output=True).stdout


def warn(message):
    """Print one GitHub Actions warning; artifact text cannot forge commands.

    Member names, sonames and dependency strings are artifact-controlled,
    so escape the workflow-command payload (% first, then CR/LF) and drop
    any remaining control characters: the output is always exactly one
    `::warning::` line, never a smuggled `::error::`/`::add-mask::`.
    """
    text = str(message).replace("%", "%25").replace("\r", "%0D") \
        .replace("\n", "%0A")
    text = "".join(char for char in text
                   if char == "\t" or ord(char) >= 0x20 and ord(char) != 0x7F)
    print(f"::warning::{text}")


def warn_tool_once(tool, message):
    """Announce a missing optional tool at most once per run."""
    if tool in _warned_tools:
        return
    _warned_tools.add(tool)
    warn(message)


def has_tool(tool):
    return shutil.which(tool) is not None


def dependency_name(value):
    return re.split(r"[<>=]", value, maxsplit=1)[0].strip()


# Declared dependencies that legitimately live outside the configured
# Arch repositories (AUR or a sibling channel).  Every entry needs a
# reason; anything not listed here and not shipped by this repository
# must resolve in the configured repositories or the build fails.
# 2026-12-22: javascriptcoregtk-4.1 shipped in omniroute-rust-gui
# 1.2.3-27/-28 because this check only warned on unavailable names.
EXTERNAL_DEPENDENCIES = {
    "aria2-next-bin",  # pacz-bin; AUR package, operator installs it
    "python-playwright",  # python-playwright-captcha; AUR package
}


def own_package_names():
    """Package names this repository itself ships, from packages/*/.SRCINFO."""
    return set(own_package_versions())


def own_package_versions(packages_dir=None):
    """Map pkgname -> full "[epoch:]pkgver-pkgrel" this repository ships.

    Uses the same .SRCINFO parser/spec as the catalog binding (epoch and
    per-pkgname sections included) instead of a second, dumber parser.
    In the intake preflight only the candidate package directory is
    copied, so siblings are simply absent from the map there.
    """
    if packages_dir is None:
        packages_dir = Path(__file__).resolve().parent.parent / "packages"
    versions = {}
    for srcinfo in sorted(Path(packages_dir).glob("*/.SRCINFO")):
        parsed = parse_srcinfo(srcinfo.read_text(encoding="utf-8"),
                               source=str(srcinfo))
        for pkgname in parsed["packages"]:
            # Deterministic on a duplicate pkgname across pkgbases: the
            # first catalog directory in sorted order wins.
            versions.setdefault(
                pkgname, srcinfo_spec(parsed, pkgname)["version"])
    return versions


def _take_segment(text, predicate):
    end = 0
    while end < len(text) and predicate(text[end]):
        end += 1
    return text[:end], text[end:]


def _rpmvercmp(a, b):
    """pacman/rpm segment comparison for one version component."""
    if a == b:
        return 0
    while a or b:
        a = a.lstrip("._+")
        b = b.lstrip("._+")
        # '~' sorts before everything, even the end of the string;
        # '^' sorts after the end but before any further segment.
        if a.startswith("~") or b.startswith("~"):
            if not a.startswith("~"):
                return 1
            if not b.startswith("~"):
                return -1
            a, b = a[1:], b[1:]
            continue
        if a.startswith("^") or b.startswith("^"):
            if not a:
                return -1
            if not b:
                return 1
            if not a.startswith("^"):
                return 1
            if not b.startswith("^"):
                return -1
            a, b = a[1:], b[1:]
            continue
        if not a or not b:
            break
        if a[0].isdigit():
            segment_a, rest_a = _take_segment(a, str.isdigit)
            segment_b, rest_b = _take_segment(b, str.isdigit)
            if not segment_b:
                return 1  # numeric segments sort after alpha segments
            stripped_a = segment_a.lstrip("0")
            stripped_b = segment_b.lstrip("0")
            if len(stripped_a) != len(stripped_b):
                return 1 if len(stripped_a) > len(stripped_b) else -1
            if stripped_a != stripped_b:
                return 1 if stripped_a > stripped_b else -1
        else:
            segment_a, rest_a = _take_segment(a, str.isalpha)
            segment_b, rest_b = _take_segment(b, str.isalpha)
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


_VERSION = re.compile(
    r"^(?:([0-9]+):)?([A-Za-z0-9][A-Za-z0-9._+~^]*)(?:-([0-9][0-9.]*))?$")


def vercmp(a, b):
    """Compare two Arch versions "[epoch:]pkgver[-pkgrel]"; -1/0/1.

    A missing pkgrel compares only when both sides carry one, matching
    dependency semantics (`foo=1.2.3` is satisfied by `1.2.3-30`).
    Raises ValueError on a malformed version.
    """
    parsed = []
    for version in (a, b):
        match = _VERSION.fullmatch(str(version).strip())
        if not match:
            raise ValueError(f"malformed version {version!r}")
        epoch, pkgver, pkgrel = match.groups()
        parsed.append((int(epoch or 0), pkgver, pkgrel))
    (epoch_a, pkgver_a, pkgrel_a), (epoch_b, pkgver_b, pkgrel_b) = parsed
    if epoch_a != epoch_b:
        return 1 if epoch_a > epoch_b else -1
    result = _rpmvercmp(pkgver_a, pkgver_b)
    if result or not pkgrel_a or not pkgrel_b:
        return result
    return _rpmvercmp(pkgrel_a, pkgrel_b)


_DEPENDENCY = re.compile(
    r"^([A-Za-z0-9@._+-]+)\s*(>=|<=|>|<|=)?\s*(\S+)?$")


def own_dependency_satisfied(dependency, own_versions):
    """True/False when a sibling recipe decides the constraint, else None.

    Every operator is evaluated against the sibling's full
    epoch:pkgver-pkgrel (spaces around the operator included): a GUI
    pinning `omniroute-rust=1.2.3-30`, requiring `>=99`, or capping
    `<0.1` against a sibling that ships something else is an
    uninstallable pair and must not be exempted blind.  None means the
    name is not a sibling, so the caller applies its other rules.  A
    malformed constraint on a sibling name is False (fail closed).
    """
    match = _DEPENDENCY.fullmatch(str(dependency).strip())
    if not match:
        name = dependency_name(str(dependency))
        return False if name in (own_versions or {}) else None
    name, operator, wanted = match.groups()
    sibling = (own_versions or {}).get(name)
    if sibling is None:
        return None
    if not operator:
        return not wanted  # bare sibling name; trailing junk is malformed
    if not wanted:
        return False
    try:
        result = vercmp(sibling, wanted)
    except ValueError:
        return False
    return {"=": result == 0, ">=": result >= 0, ">": result > 0,
            "<=": result <= 0, "<": result < 0}[operator]


# --- catalog allowlist ---------------------------------------------------
# This file is copied alone into the intake preflight container
# (package-intake.yml), so the .SRCINFO binding is deliberately
# self-contained here instead of importing catalog_allowlist.py, which
# holds the publish-side planner.  Tests cross-check both parsers against
# the real catalog so they cannot drift apart silently.
PKGVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~^]*$")
PKGREL = re.compile(r"^[0-9][0-9.]*$")
# makepkg auto-generates soname provides/depends (libfoo.so=1-64); those
# are the only provides/depends an artifact may carry beyond the .SRCINFO
# declaration, and a provide is only honoured when the payload actually
# ships that library (see _soname_provide_backed).  The version charset
# is pacman's, so `libssl.so=>=999` or `evil.so=1;rm` never parse.
SONAME_PROVIDES = re.compile(
    r"^([A-Za-z0-9._+-]+\.so(?:\.[0-9]+)*)"
    r"(?:=([A-Za-z0-9._+~^]+(?:-(?:32|64))?))?$")
# .PKGINFO key -> .SRCINFO key ("conflict" is singular in .PKGINFO).
RELATIONS = {"provides": "provides", "conflict": "conflicts", "replaces": "replaces"}
# .PKGINFO key -> .SRCINFO key for the metadata bound exactly to git:
# an artifact may not pull undeclared dependencies, join undeclared
# groups, or mark undeclared paths as backup= config.
BOUND_METADATA = {"depend": "depends", "optdepend": "optdepends",
                  "group": "groups", "backup": "backup"}
# The one legitimate setuid file in the catalog: Chromium's sandbox
# helper, chmod 4755 in packages/ungoogled-chromium-bin/PKGBUILD.  Any
# other setuid/setgid regular file is rejected; adding an exception is a
# deliberate, reviewed-in-git change to this table, never an artifact's
# own claim.
SETUID_ALLOWLIST = {
    ("ungoogled-chromium-bin", "ungoogled-chromium-bin",
     "usr/lib/chromium/chrome-sandbox"),
}
ROOT_MEMBERS = {".PKGINFO", ".MTREE", ".BUILDINFO"}


def parse_srcinfo(text, source=".SRCINFO"):
    """Parse .SRCINFO into global attributes plus per-pkgname sections."""
    parsed = {"pkgbase": None, "global": {}, "packages": {}}
    section = parsed["global"]
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not key or not value:
            raise ValueError(f"{source}:{lineno}: malformed .SRCINFO line {line!r}")
        if key == "pkgbase":
            if parsed["pkgbase"] is not None or section is not parsed["global"]:
                raise ValueError(f"{source}:{lineno}: duplicate or misplaced pkgbase")
            parsed["pkgbase"] = value
            continue
        if key == "pkgname":
            if not NAME.fullmatch(value) or value in parsed["packages"]:
                raise ValueError(f"{source}:{lineno}: invalid or duplicate pkgname {value!r}")
            section = parsed["packages"][value] = {}
            continue
        section.setdefault(key, []).append(value)
    if not parsed["pkgbase"] or not NAME.fullmatch(parsed["pkgbase"]):
        raise ValueError(f"{source}: missing or invalid pkgbase")
    if not parsed["packages"]:
        raise ValueError(f"{source}: declares no pkgname")
    return parsed


def _srcinfo_scalar(parsed, pkgname, key):
    values = parsed["packages"].get(pkgname, {}).get(key) \
        or parsed["global"].get(key) or []
    return values[0] if values else None


def _srcinfo_values(parsed, pkgname, key, arch=None):
    """Union of global/per-package/arch values (the allowed set)."""
    keys = [key] + ([f"{key}_{arch}"] if arch else
                    [name for name in list(parsed["global"])
                     + list(parsed["packages"].get(pkgname, {}))
                     if name.startswith(key + "_")])
    if arch == "any":
        # Built on x86_64, makepkg may merge depends_x86_64 into an
        # arch=any artifact; allow it (but do not require it below).
        keys.append(f"{key}_x86_64")
    result = []
    for name in keys:
        for scope in (parsed["global"], parsed["packages"].get(pkgname, {})):
            for value in scope.get(name, []):
                if value not in result:
                    result.append(value)
    return result


def _srcinfo_effective_values(parsed, pkgname, key, arch=None):
    """Values makepkg actually puts in this pkgname's .PKGINFO.

    Split-package override semantics: a per-pkgname section value
    replaces the global value for that key (depends=(a b) globally
    plus depends=(c) in package_foo() ships only c), it does not
    union with it.  Arch variants merge on top of the base key.
    """
    section = parsed["packages"].get(pkgname, {})
    result = []
    variants = [key]
    if arch and arch != "any":
        variants.append(f"{key}_{arch}")
    for name in variants:
        values = section.get(name)
        if values is None:
            values = parsed["global"].get(name, [])
        for value in values:
            if value not in result:
                result.append(value)
    return result


def srcinfo_spec(parsed, pkgname, arch=None):
    """The exact identity one catalog pkgname is allowed to be signed as."""
    if pkgname not in parsed["packages"]:
        raise ValueError(f"{parsed['pkgbase']}: {pkgname!r} is not in .SRCINFO")
    epoch = _srcinfo_scalar(parsed, pkgname, "epoch")
    pkgver = _srcinfo_scalar(parsed, pkgname, "pkgver")
    pkgrel = _srcinfo_scalar(parsed, pkgname, "pkgrel")
    arches = _srcinfo_values(parsed, pkgname, "arch")
    if epoch is not None and not epoch.isdigit():
        raise ValueError(f"{pkgname}: invalid epoch {epoch!r}")
    if epoch is not None and int(epoch) == 0:
        epoch = None  # makepkg omits epoch 0 from the artifact version
    if not pkgver or not PKGVER.fullmatch(pkgver):
        raise ValueError(f"{pkgname}: missing or invalid pkgver {pkgver!r}")
    if not pkgrel or not PKGREL.fullmatch(pkgrel):
        raise ValueError(f"{pkgname}: missing or invalid pkgrel {pkgrel!r}")
    if not arches:
        raise ValueError(f"{pkgname}: .SRCINFO declares no arch")
    version = f"{pkgver}-{pkgrel}"
    return {
        "pkgbase": parsed["pkgbase"], "pkgname": pkgname, "epoch": epoch,
        "pkgver": pkgver, "pkgrel": pkgrel,
        "version": f"{epoch}:{version}" if epoch else version,
        "arch": arches,
        "relations": {srcinfo_key: _srcinfo_values(parsed, pkgname, srcinfo_key, arch)
                      for srcinfo_key in RELATIONS.values()},
        # Bound metadata (depends/optdepends/groups/backup), arch-aware
        # like relations: check_artifact_against_spec holds the artifact
        # to exactly these values, modulo makepkg soname depends.
        # Effective (override-aware) values must all be present;
        # the union is what may be present.  Keeping both is what
        # lets a split override ship only its own depends while an
        # artifact-only depend is still rejected.
        **{srcinfo_key: _srcinfo_effective_values(
               parsed, pkgname, srcinfo_key, arch)
           for srcinfo_key in BOUND_METADATA.values()},
        **{f"{srcinfo_key}_allowed": _srcinfo_values(
               parsed, pkgname, srcinfo_key, arch)
           for srcinfo_key in BOUND_METADATA.values()},
        "install": _srcinfo_scalar(parsed, pkgname, "install"),
        "changelog": _srcinfo_scalar(parsed, pkgname, "changelog"),
    }


def catalog_srcinfo(expected_pkgbase):
    """Load packages/<pkgbase>/.SRCINFO relative to this script.

    Works in the full checkout and in the intake preflight, which copies
    this script plus the single candidate package directory.
    """
    path = Path(__file__).resolve().parent.parent / "packages" \
        / expected_pkgbase / ".SRCINFO"
    if not path.is_file():
        raise ValueError(
            f"no catalog .SRCINFO for {expected_pkgbase!r} at {path}; "
            "an artifact with no git catalog entry is never validated "
            "against itself")
    parsed = parse_srcinfo(path.read_text(encoding="utf-8"), source=str(path))
    if parsed["pkgbase"] != expected_pkgbase:
        raise ValueError(
            f".SRCINFO pkgbase {parsed['pkgbase']!r} != expected {expected_pkgbase!r}")
    return parsed


def _soname_provide_backed(value, payload_files):
    """True when an undeclared soname provide is backed by a shipped library.

    makepkg generates `libfoo.so=1-64` from a shipped `libfoo.so.1*`
    under a library root.  A claim with no such payload member (the
    `libssl.so=999` dependency-hijack shape), or one "backed" only by a
    file under usr/share/doc, is not honoured.  payload_files=None means
    the caller supplied no payload evidence: fail closed.
    """
    match = SONAME_PROVIDES.fullmatch(value)
    if not match or payload_files is None:
        return False
    soname, version = match.groups()
    wanted = {soname}
    if version:
        bare = re.sub(r"-(?:32|64)$", "", version)
        wanted.add(f"{soname}.{bare}")
        prefix = f"{soname}.{bare}."
    else:
        prefix = soname + "."
    for path in payload_files:
        normalized = normalize_member_path(path)
        if not normalized:
            continue
        base = posixpath.basename(normalized)
        if base not in wanted and not base.startswith(prefix):
            continue
        if normalized.startswith(("usr/lib/", "usr/lib32/", "opt/")) \
                or "/lib/" in f"/{normalized}" \
                or "/lib32/" in f"/{normalized}" \
                or "/lib64/" in f"/{normalized}":
            return True
    return False


def check_artifact_against_spec(metadata, spec, filename, payload_files=None):
    """Deterministic identity/relation errors for one artifact (pure).

    payload_files is the shipped file+link paths, used only to decide
    whether an undeclared makepkg soname provide is backed by a real
    library in the payload; without it such a provide is rejected.
    """
    errors = []

    def single(key):
        values = metadata.get(key, [])
        return values[0] if len(values) == 1 else None

    for key, wanted in (("pkgbase", spec["pkgbase"]), ("pkgname", spec["pkgname"]),
                        ("pkgver", spec["version"])):
        actual = single(key)
        if actual != wanted:
            errors.append(f".PKGINFO {key} {actual!r} != .SRCINFO {wanted!r}")
    arch = single("arch")
    if arch not in spec["arch"] or arch not in {"x86_64", "any"}:
        errors.append(f".PKGINFO arch {arch!r} is not in .SRCINFO arch "
                      f"{spec['arch']} for this repository")
    wanted_name = (f"{spec['pkgname']}-{spec['pkgver']}-{spec['pkgrel']}"
                   f"-{arch}.pkg.tar.zst")
    if filename != wanted_name:
        errors.append(f"artifact filename {filename!r} != expected {wanted_name!r}")
    for pkginfo_key, srcinfo_key in RELATIONS.items():
        allowed = set(spec["relations"].get(srcinfo_key, []))
        for value in metadata.get(pkginfo_key, []):
            if value in allowed:
                continue
            if pkginfo_key == "provides" \
                    and _soname_provide_backed(value, payload_files):
                continue  # makepkg-generated, payload-backed soname provide
            errors.append(
                f"undeclared {srcinfo_key} {value!r}: not in "
                f"packages/{spec['pkgbase']}/.SRCINFO "
                f"(declared: {sorted(allowed)}); artifact-only relations "
                "are never signed")
    # depends/optdepends/groups/backup are bound to .SRCINFO exactly:
    # identity alone would let a matching artifact pull arbitrary
    # dependencies (including sibling scriptlets), join install groups
    # or mark arbitrary paths as backup= config at install time.  The
    # one legitimate artifact-only addition is a makepkg-generated
    # soname depend (libfoo.so=1-64); declared depends must all be
    # present, so a dropped dependency is caught too.  A spec without
    # a bound key (hand-built by an older caller) skips that key;
    # srcinfo_spec always supplies all four.
    for pkginfo_key, srcinfo_key in BOUND_METADATA.items():
        declared = spec.get(srcinfo_key)
        if declared is None:
            continue
        actual = list(metadata.get(pkginfo_key, []))
        allowed = spec.get(f"{srcinfo_key}_allowed", declared)
        if len(actual) != len(set(actual)):
            errors.append(f"duplicate .PKGINFO {pkginfo_key} entries "
                          f"{sorted(actual)}; makepkg never emits duplicates")
        for value in actual:
            if value in allowed:
                continue
            if pkginfo_key == "depend" and SONAME_PROVIDES.fullmatch(value):
                continue  # makepkg-generated soname depend
            errors.append(
                f"undeclared {srcinfo_key} {value!r}: not in "
                f"packages/{spec['pkgbase']}/.SRCINFO "
                f"(declared: {sorted(allowed)}); artifact-only "
                f"{srcinfo_key} are never signed")
        for value in declared:
            if value not in actual:
                errors.append(
                    f"declared {srcinfo_key} {value!r} from "
                    f"packages/{spec['pkgbase']}/.SRCINFO is missing from "
                    "the artifact .PKGINFO")
    return errors


def normalize_member_path(name):
    """Canonical archive member path, or None when it escapes the root.

    Collapses the variants makepkg never emits but a crafted archive
    can (``./``, ``.//``, ``a/./b``, trailing ``/``) so every check
    sees one spelling per member; ``..`` and absolute paths have no
    canonical in-package form.
    """
    text = str(name)
    if text.startswith("/"):
        return None
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    return "/".join(parts)


# Root dotfiles makepkg emits; .INSTALL/.CHANGELOG join only when the
# recipe declares install=/changelog=.
ROOT_DOTFILES = ROOT_MEMBERS | {".INSTALL", ".CHANGELOG"}
# Top-level directories a package may install into.  bin/sbin/lib/lib64
# are merged-usr symlinks on Arch (shipping through them is a conflict
# or a write-through), and anything else at the root is payload policy
# the catalog never uses.
ALLOWED_TOP_LEVEL = {"usr", "etc", "var", "opt", "boot", "srv", "home",
                     "root", "tmp", "run"}
# Credential files no catalog package may ship or overwrite.
SENSITIVE_PATHS = {"etc/shadow", "etc/gshadow", "etc/passwd",
                   "etc/group", "etc/sudoers"}


def check_root_members(members, spec, payload=None):
    """Member-list policy: duplicates, root members, payload paths (pure).

    Only declared scriptlets/changelogs may ride at the archive root,
    root dotfiles must be regular files (payload, when supplied, says
    which members are links/dirs/special), duplicate members under any
    spelling are rejected, and payload paths stay inside the allowed
    top-level directories away from credential files.
    """
    errors = []
    allowed = set(ROOT_MEMBERS)
    if spec["install"]:
        allowed.add(".INSTALL")
    if spec["changelog"]:
        allowed.add(".CHANGELOG")
    normalized = []
    for member in members:
        path = normalize_member_path(member)
        if path is None:
            errors.append(f"unsafe archive member path {member!r}")
            continue
        if path:
            normalized.append(path)
    seen, duplicates = set(), []
    for path in normalized:
        if path in seen and path not in duplicates:
            duplicates.append(path)
        seen.add(path)
    for path in sorted(duplicates):
        errors.append(
            f"duplicate archive member {path!r}; which copy pacman "
            "would extract is not something a signing gate guesses at")
    roots = {path for path in normalized if "/" not in path}
    for path in sorted(set(normalized)):
        top, _, _ = path.partition("/")
        if "/" not in path:
            if path.startswith("."):
                if path not in allowed:
                    errors.append(
                        f"undeclared root member {path!r} in artifact "
                        f"(allowed: {sorted(allowed)}); an .INSTALL "
                        "scriptlet must be declared with install= in "
                        "the recipe/.SRCINFO")
            elif path not in ALLOWED_TOP_LEVEL:
                errors.append(
                    f"root-level payload member {path!r} in artifact; "
                    "packages install under "
                    f"{sorted(ALLOWED_TOP_LEVEL)}, never at the root")
            continue
        if top not in ALLOWED_TOP_LEVEL:
            errors.append(
                f"payload member {path!r} installs under top-level "
                f"{top!r}, outside the allowed {sorted(ALLOWED_TOP_LEVEL)} "
                "(bin/sbin/lib/lib64 are merged-usr symlinks on Arch)")
        if posixpath.basename(path) in ROOT_DOTFILES:
            errors.append(
                f"package metadata member {path!r} below the archive "
                "root; .PKGINFO/.INSTALL/.MTREE/.BUILDINFO/.CHANGELOG "
                "only ever ride at the root")
        if path in SENSITIVE_PATHS:
            errors.append(
                f"payload member {path!r} is a system credential file; "
                "no catalog package ships or overwrites it")
    if payload is not None:
        links = {normalize_member_path(path)
                 for path in payload.get("links", [])}
        regular = {normalize_member_path(path)
                   for path in payload.get("files", [])}
        for path in sorted(roots & regular):
            if not path.startswith("."):
                errors.append(
                    f"root-level payload file {path!r} in artifact; "
                    "packages install under "
                    f"{sorted(ALLOWED_TOP_LEVEL)}, never at the root")
        for path in sorted(roots & ROOT_DOTFILES):
            if path in links:
                errors.append(
                    f"root member {path!r} is a symlink/hardlink, not a "
                    "regular file; scriptlets and metadata must be the "
                    "regular files makepkg emits")
            elif path not in regular:
                errors.append(
                    f"root member {path!r} is not a regular file in "
                    "the payload scan")
    if spec["install"] and ".INSTALL" not in roots:
        errors.append(f".SRCINFO declares install={spec['install']} but the "
                      "artifact has no .INSTALL member")
    if ".PKGINFO" not in roots:
        errors.append("artifact has no .PKGINFO member")
    return errors


def unsafe_mode_entries(payload, pkgbase, pkgname):
    """Setuid/setgid files and world-writable members (pure).

    World-writable sticky directories are legitimate only as the /tmp
    pattern itself (tmp, var/tmp): a sticky world-writable usr/bin
    still lets anyone create new executables in a PATH directory, so
    everywhere else it is the same error as non-sticky.  Setgid
    directories are left alone; setuid/setgid regular files are not,
    apart from SETUID_ALLOWLIST.
    """
    errors = []
    for name, mode, kind in (payload or {}).get("modes", []):
        if kind == "file" and mode & 0o6000:
            if (pkgbase, pkgname, name) in SETUID_ALLOWLIST and mode & 0o4000 \
                    and not mode & 0o2000:
                continue
            errors.append(f"setuid/setgid file {name} (mode {mode:04o}) is "
                          "not in the catalog setuid allowlist")
        if mode & 0o002 and not (kind == "dir" and mode & 0o1000
                                 and name in {"tmp", "var/tmp"}):
            errors.append(f"world-writable {kind} {name} (mode {mode:04o})")
    for name in (payload or {}).get("special", []):
        errors.append(f"special file member {name} (device/fifo) must not "
                      "ship in a package")
    return errors


def fail_with_evidence(message, evidence):
    """Reject with a complete evidence bundle for LLM-fallback diagnosis."""
    bundle = {"schema": "arch-binary/validate-evidence/v1",
              "decision": "reject", "error": message, **evidence}
    print("EVIDENCE_BUNDLE_BEGIN", file=sys.stderr)
    print(json.dumps(bundle, indent=2, sort_keys=True, default=str),
          file=sys.stderr)
    print("EVIDENCE_BUNDLE_END", file=sys.stderr)
    # The message reaches the log as-is; artifact-controlled text in it
    # must not be able to start a forged workflow-command line.
    raise SystemExit(" ".join(str(message).splitlines()))


def pacman_resolves(dependency):
    """True when pacman can resolve the dependency (name, provides, version)."""
    result = subprocess.run(
        ["pacman", "-S", "--print", "--noconfirm", dependency],
        text=True, capture_output=True)
    return result.returncode == 0


def verify_dependencies(dependencies, own_packages=None, own_versions=None):
    """Hard gate: every declared dependency must resolve or be a named exception.

    Runs in the clean build container against current Arch repositories,
    so this is the clean-install resolution check: a package whose
    depends pacman cannot resolve never reaches publish.
    """
    result = subprocess.run(["pacman", "-T", *dependencies], text=True, capture_output=True)
    if result.returncode == 0:
        return
    unsatisfied = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not unsatisfied:
        raise SystemExit(f"could not evaluate declared dependencies: {result.stderr.strip()[:300]}")
    if own_versions is None and own_packages is None:
        own_versions = own_package_versions()
    if own_packages is None:
        own_packages = set(own_versions or ())
    unavailable = []
    missing = []
    for dependency in unsatisfied:
        name = dependency_name(dependency)
        versioned = bool(re.search(r"[<>=]", dependency))
        if dependency.lstrip().startswith("-"):
            # Never hand an artifact-controlled option to pacman.
            unavailable.append(dependency)
            continue
        if name in own_packages:
            satisfied = own_dependency_satisfied(
                dependency, own_versions or {})
            if satisfied is True:
                warn("declared dependency is provided outside the "
                     f"configured repositories: {dependency}")
                continue
            if satisfied is False:
                unavailable.append(
                    f"{dependency} (sibling recipe ships "
                    f"{(own_versions or {}).get(name)})")
                continue
            # Own name but no sibling version to check against (the
            # caller named the package without its recipe): a bare
            # name is exempt, a version constraint is unverifiable
            # and fails closed instead of waving through.
            if versioned:
                unavailable.append(
                    f"{dependency} (own-repo dependency with no sibling "
                    "recipe version available to verify it against)")
                continue
            warn("declared dependency is provided outside the "
                 f"configured repositories: {dependency}")
            continue
        if name in EXTERNAL_DEPENDENCIES:
            if versioned:
                # The external allowlist carries no version data, so a
                # constraint on it cannot be verified; catalog entries
                # are bare names.  Fail closed rather than exempt any
                # version (`aria2-next-bin>=999`).
                unavailable.append(
                    f"{dependency} (versioned dependency on external "
                    "allowlist entry with no version to verify against)")
                continue
            warn("declared dependency is provided outside the "
                 f"configured repositories: {dependency}")
        elif pacman_resolves(dependency):
            missing.append(dependency)
        else:
            unavailable.append(dependency)
    if unavailable:
        raise SystemExit(
            "declared dependencies cannot be resolved in the configured "
            "repositories (package would be uninstallable): " + ", ".join(unavailable))
    if missing:
        raise SystemExit("declared dependencies are available but were not installed: " + ", ".join(missing))


def is_entry_point_member(name):
    """Entry points run on the package architecture; bundled prebuilds may target others."""
    return any(part in {"bin", "sbin"} for part in name.split("/")[:-1])


def is_elf(head):
    """True when the first bytes of a member are the ELF magic number."""
    return bytes(head[: len(ELF_MAGIC)]) == ELF_MAGIC


ELF_MACHINES = {3: "Intel 80386", 20: "PowerPC", 21: "PowerPC64",
                40: "ARM", 62: "Advanced Micro Devices X86-64",
                183: "AArch64", 243: "RISC-V"}


def parse_elf_machine(head):
    """Machine name from the ELF header alone (e_machine at offset 18).

    This is what lets entry points of any size/count be
    architecture-checked from a streamed 64-byte header instead of
    retaining whole members up to a cap and refusing the rest.
    """
    if len(head) < 20 or not is_elf(head):
        return ""
    endian = "little" if head[5] == 1 else "big" if head[5] == 2 else None
    if endian is None:
        return ""
    machine = int.from_bytes(head[18:20], endian)
    return ELF_MACHINES.get(machine, f"ELF machine {machine}")


def parse_readelf_machine(text):
    """Extract the `Machine:` value from `readelf -h` output."""
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip() == "Machine":
            return value.strip()
    return ""


def elf_matches_arch(machine, arch):
    """True when an ELF machine matches the package architecture.

    Only x86_64 is constrained; `any` packages carry no machine expectation.
    """
    expected = ARCH_MACHINES.get(arch)
    if not expected:
        return True
    return bool(machine) and expected in machine


def linker_names(text):
    """Extract unique DT_NEEDED sonames from `readelf -d` output."""
    names = []
    for line in text.splitlines():
        if "(NEEDED)" not in line:
            continue
        match = re.search(r"\[([^\]]+)\]", line)
        if not match:
            continue
        name = match.group(1).strip()
        if name and name not in names:
            names.append(name)
    return names


def parse_desktop_entry(text):
    """Parse a desktop entry into its first value per key."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key or key in values:
            continue
        values[key] = value.strip()
    return values


def desktop_icons(text):
    """Return the Icon= values of a desktop entry, one per group entry."""
    icons = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator and key.strip() == "Icon":
            value = value.strip()
            if value and value not in icons:
                icons.append(value)
    return icons


def icon_names(files):
    """Basenames (with and without suffix) of icon files shipped by the payload."""
    names = set()
    for path in files:
        if not path.startswith(ICON_ROOTS):
            continue
        base = posixpath.basename(path)
        if not base:
            continue
        names.add(base)
        names.add(posixpath.splitext(base)[0])
    return names


def icon_reference_matches(icon, files, names=None):
    """True when an Icon= value resolves to an icon shipped by the payload."""
    if not icon:
        return True
    if icon.startswith("/"):
        return icon.lstrip("/") in files
    names = icon_names(files) if names is None else names
    candidate = posixpath.basename(icon)
    return candidate in names or posixpath.splitext(candidate)[0] in names


def has_license_file(files):
    """True when the payload installs a file under usr/share/licenses/."""
    return any(
        path.startswith(LICENSE_ROOT) and posixpath.basename(path) for path in files
    )


def license_needs_warning(files, licenses):
    """True when no license file is shipped and the PKGINFO license is not 'custom'."""
    if any(value.strip().lower().split(":")[0] == "custom" for value in licenses):
        return False
    return not has_license_file(files)


def provided_libraries(files):
    """Sonames the package itself ships, taken from payload basenames."""
    return {posixpath.basename(path) for path in files if path}


def missing_libraries(needed, provided, resolve):
    """Sonames neither packaged nor resolvable; a failing resolver never fails the build."""
    missing = []
    for soname in needed:
        if soname in provided or soname in missing:
            continue
        try:
            resolved = bool(resolve(soname))
        except Exception:
            resolved = True
        if not resolved:
            missing.append(soname)
    return missing


def pacman_file_provider(soname):
    """True when the configured repositories own a file with this soname."""
    result = subprocess.run(["pacman", "-Fq", soname], text=True, capture_output=True)
    return result.returncode == 0 and bool(result.stdout.strip())


def scan_stream(stream):
    """Stream an uncompressed package tar once and keep what the advisory checks need.

    Streaming keeps memory bounded: only the first bytes of every regular member,
    the bounded ELF members and the bounded desktop entries are retained.
    """
    payload = {
        "files": [],
        "dirs": [],
        "links": [],
        "link_targets": [],
        "elves": [],
        "elf_bytes": 0,
        "elf_skipped": 0,
        "elf_skipped_entry_points": 0,
        "elf_header_only": [],
        "desktop": [],
        "modes": [],
        "special": [],
    }
    retained_full = {True: 0, False: 0}
    retained_entry = 0
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            # One canonical spelling per member, so `.//.INSTALL` and
            # `././.INSTALL` are the root member they claim to be.
            # Escaping names keep their raw form for the member-list
            # check to reject; they never match a canonical path here.
            name = normalize_member_path(member.name)
            if name is None:
                name = member.name
            if not name:
                continue  # the "./" root directory entry itself
            if member.isdir():
                payload["dirs"].append(name)
                payload["modes"].append((name, member.mode, "dir"))
                continue
            if member.issym() or member.islnk():
                payload["links"].append(name)
                payload["link_targets"].append(
                    (name, member.linkname,
                     "hardlink" if member.islnk() else "symlink"))
                continue
            if not member.isreg():
                payload["special"].append(name)
                continue
            payload["modes"].append((name, member.mode, "file"))
            payload["files"].append(name)
            handle = archive.extractfile(member)
            if handle is None:
                continue
            head = handle.read(ELF_HEADER_BYTES)
            if is_elf(head):
                entry_point = is_entry_point_member(name)
                retained = retained_full[entry_point]
                header_retained = retained_entry
                if member.size <= MAX_ELF_BYTES \
                        and retained < MAX_ELF_INSPECTIONS \
                        and payload["elf_bytes"] + member.size \
                        <= MAX_ELF_TOTAL_BYTES:
                    data = head + handle.read(MAX_ELF_BYTES)
                    payload["elf_bytes"] += len(data)
                    retained_full[entry_point] += 1
                    retained_entry += 1 if entry_point else 0
                    payload["elves"].append((name, data, entry_point))
                elif entry_point \
                        and header_retained < MAX_ELF_HEADER_INSPECTIONS:
                    # Too large/many to retain whole: the streamed
                    # header still proves the architecture.
                    retained_entry += 1
                    payload["elves"].append((name, head, entry_point))
                    payload["elf_header_only"].append(name)
                else:
                    payload["elf_skipped"] += 1
                    if entry_point:
                        payload["elf_skipped_entry_points"] += 1
                    continue
            elif name.startswith(APPLICATIONS_ROOT) and name.endswith(".desktop"):
                text = head + handle.read(MAX_DESKTOP_BYTES)
                payload["desktop"].append((name, text.decode("utf-8", "replace")))
    return payload


def scan_payload(package):
    """Decompress and stream the package; return None when the payload cannot be read."""
    process = subprocess.Popen(
        ["zstd", "-dc", str(package)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    try:
        return scan_stream(process.stdout)
    except (tarfile.TarError, OSError, EOFError) as error:
        warn(f"could not inspect the payload of {package.name}: {error}")
        return None
    finally:
        if process.stdout is not None:
            process.stdout.close()
        process.wait()


def readelf_machine(path):
    result = subprocess.run(["readelf", "-h", str(path)], text=True, capture_output=True)
    return parse_readelf_machine(result.stdout) if result.returncode == 0 else ""


def readelf_needed(path):
    result = subprocess.run(["readelf", "-d", str(path)], text=True, capture_output=True)
    if result.returncode != 0:
        return []
    return linker_names(result.stdout)


def inspect_elfs(payload):
    """Header facts for every retained ELF; readelf adds DT_NEEDED.

    Machine comes from the ELF header itself, so header-only entry
    points (too large/many to retain whole) are still inspected and
    a missing readelf no longer blinds the architecture gate.
    """
    if not payload or not payload["elves"]:
        return []
    header_only = set(payload.get("elf_header_only", []))
    facts = []
    with tempfile.TemporaryDirectory() as workdir:
        for index, (name, data, entry_point) in enumerate(payload["elves"]):
            machine = parse_elf_machine(data)
            needed = []
            if name not in header_only and has_tool("readelf"):
                member = Path(workdir) / f"member-{index}.elf"
                member.write_bytes(data)
                machine = machine or readelf_machine(member)
                needed = readelf_needed(member)
            facts.append({"member": name, "entry_point": entry_point,
                          "machine": machine, "needed": needed})
    return facts


def enforce_elf_architecture(package, payload, facts, arch):
    """HARD: every entry-point ELF must provably match the package arch.

    Fail closed, never warn-and-pass, on the entry points: an unreadable
    machine, a missing inspection fact (e.g. no readelf), or an entry
    point skipped by the inspection caps is an error, because padding
    with benign ELFs must not push a foreign-arch binary past the gate.
    Bundled non-entry ELFs keep the advisory warning.
    """
    payload = payload or {}
    skipped = payload.get("elf_skipped", 0)
    skipped_entry = payload.get("elf_skipped_entry_points", 0)
    if arch not in ARCH_MACHINES:
        if skipped:
            warn(
                f"{package.name}: inspected {len(facts)} ELF member(s) and "
                f"skipped {skipped} more"
            )
        return
    if skipped_entry:
        raise SystemExit(
            f"{package.name}: {skipped_entry} entry-point ELF member(s) "
            "exceeded the inspection caps and were not architecture-"
            "checked; refusing to validate entry points blind")
    if skipped:
        warn(
            f"{package.name}: inspected {len(facts)} ELF member(s) and "
            f"skipped {skipped} bundled member(s)"
        )
    failing, bundled = [], []
    inspected = {fact["member"] for fact in facts}
    for name, _data, entry_point in payload.get("elves", []):
        if entry_point and name not in inspected:
            failing.append(f"{name} (not inspected)")
    for fact in facts:
        if not fact["machine"]:
            if fact["entry_point"]:
                failing.append(f"{fact['member']} (unreadable ELF header)")
            else:
                warn(f"{package.name}: could not read the ELF header of "
                     f"{fact['member']}")
            continue
        if elf_matches_arch(fact["machine"], arch):
            continue
        target = failing if fact["entry_point"] else bundled
        target.append(f"{fact['member']} ({fact['machine']})")
    if bundled:
        warn(
            f"{package.name}: {len(bundled)} bundled non-{arch} ELF file(s) shipped for other platforms: "
            + ", ".join(bundled[:3])
        )
    if failing:
        raise SystemExit(
            f"entry point architecture does not match {arch} in {package.name}: "
            + ", ".join(failing[:5])
        )


def report_missing_libraries(package, payload, facts):
    """ADVISORY: DT_NEEDED sonames neither packaged nor owned by a repository."""
    if payload is None or not facts:
        return
    needed = []
    for fact in facts:
        for soname in fact["needed"]:
            if soname not in needed:
                needed.append(soname)
    if not needed:
        return
    if not has_tool("readelf"):
        return
    if not has_tool("pacman"):
        warn_tool_once("pacman", "pacman is not installed; skipping shared library resolution")
        return
    if not pacman_file_provider(PACMAN_DATABASE_PROBE):
        warn_tool_once(
            "pacman-files",
            "pacman files database is unavailable; skipping shared library resolution",
        )
        return
    missing = missing_libraries(needed, provided_libraries(payload["files"]), pacman_file_provider)
    for soname in missing[:MAX_ADVISORY_LINES]:
        warn(f"{package.name}: shared library is neither packaged nor available from a repository: {soname}")
    if len(missing) > MAX_ADVISORY_LINES:
        warn(f"{package.name}: {len(missing) - MAX_ADVISORY_LINES} further unresolved shared library entry(ies) omitted")


def report_desktop_entries(package, payload):
    """ADVISORY: desktop entries need icons that the package actually ships."""
    if payload is None or not payload["desktop"]:
        return
    files = payload["files"]
    if not any(path.startswith("usr/share/icons/") for path in files):
        warn(f"{package.name}: desktop entries are installed but the package ships no usr/share/icons/ entry")
        return
    names = icon_names(files)
    for name, text in payload["desktop"]:
        icons = desktop_icons(text)
        if not icons:
            warn(f"{package.name}: desktop entry declares no Icon= value: {name}")
        for icon in icons:
            if not icon_reference_matches(icon, files, names):
                warn(f"{package.name}: desktop entry icon is not shipped by the package: {name} Icon={icon}")


def report_license(package, payload, metadata):
    """ADVISORY: a non-custom license should ship its text under usr/share/licenses/."""
    if payload is None:
        return
    licenses = metadata.get("license", [])
    if not license_needs_warning(payload["files"], licenses):
        return
    declared = ", ".join(value for value in licenses if value) or "none"
    warn(
        f"{package.name}: no license file under usr/share/licenses/ and license is not 'custom' "
        f"({declared})"
    )


def report_namcap(package):
    """ADVISORY: surface namcap findings as warnings, capped and never failing."""
    if not has_tool("namcap"):
        warn_tool_once("namcap", "namcap is not installed; skipping namcap findings")
        return
    result = subprocess.run(["namcap", str(package)], text=True, capture_output=True)
    lines = [
        line.strip()
        for line in (result.stdout + result.stderr).splitlines()
        if line.strip()
    ]
    for line in lines[:MAX_NAMCAP_LINES]:
        warn(f"namcap: {line}")
    if len(lines) > MAX_NAMCAP_LINES:
        warn(f"namcap: {len(lines) - MAX_NAMCAP_LINES} further line(s) omitted")


def check_link_targets(payload, members):
    """Structured link-escape check from the tar scan (pure).

    Returns (errors, warnings).  Uses member.linkname recorded by
    scan_stream instead of parsing `bsdtar -tvf` human text, where a
    member name containing spaces or " -> " misparsed.  Hardlink
    targets are archive member names; symlink targets resolve against
    the link's directory.  Absolute symlinks must land inside the
    package contents, as before.
    """
    errors, warnings = [], []
    installed = {normalize_member_path(path) for path in members}
    installed.discard(None)
    for member_path, target, kind in (payload or {}).get("link_targets", []):
        if kind == "hardlink":
            normalized = normalize_member_path(target)
            if normalized is None or normalized not in installed:
                errors.append(
                    f"hardlink target leaves the package contents: "
                    f"{member_path} -> {target}")
            continue
        if target.startswith("/"):
            if posixpath.normpath(target).lstrip("/") not in installed:
                errors.append(
                    f"link target leaves the package contents: "
                    f"{member_path} -> {target}")
            else:
                warnings.append(
                    f"absolute symlink inside the package: "
                    f"{member_path} -> {target}")
            continue
        resolved = posixpath.normpath(
            posixpath.join(posixpath.dirname(member_path), target))
        if resolved == ".." or resolved.startswith("../"):
            errors.append(f"unsafe link target: {member_path} -> {target}")
    return errors, warnings


def main():
    args = sys.argv[2:]
    check_dependencies = bool(args and args[0] == "--check-dependencies")
    if check_dependencies:
        args = args[1:]
    if len(sys.argv) < 3 or not args:
        raise SystemExit("usage: validate-package.py EXPECTED-PKGBASE [--check-dependencies] PACKAGE...")
    expected = sys.argv[1]
    if not NAME.fullmatch(expected):
        raise SystemExit(f"invalid expected pkgbase: {expected!r}")
    try:
        parsed = catalog_srcinfo(expected)
        catalog_specs = {pkgname: srcinfo_spec(parsed, pkgname)
                         for pkgname in parsed["packages"]}
    except (OSError, ValueError) as error:
        fail_with_evidence(str(error), {"expected_pkgbase": expected})
    seen = set()
    seen_files = set()
    for package in map(Path, args):
        try:
            info = output("bsdtar", "-xOf", str(package), ".PKGINFO")
        except Exception as error:
            fail_with_evidence(
                f"could not read .PKGINFO from {package.name}: {error}",
                {"expected_pkgbase": expected, "artifact": package.name,
                 "catalog": catalog_specs})
        metadata = {}
        for line in info.splitlines():
            key, sep, value = line.partition(" = ")
            if sep:
                metadata.setdefault(key, []).append(value.strip())
        name = metadata.get("pkgname", [""])[0]
        arch = metadata.get("arch", [""])[0]
        evidence = {"expected_pkgbase": expected, "artifact": package.name,
                    "artifact_metadata": metadata, "catalog": catalog_specs}
        if name not in catalog_specs:
            fail_with_evidence(
                f"invalid metadata in {package.name}: pkgname={name!r} is not "
                f"declared in packages/{expected}/.SRCINFO "
                f"(declared: {sorted(catalog_specs)}); extras are never signed",
                evidence)
        if name in seen:
            fail_with_evidence(f"duplicate package name: {name}", evidence)
        if package.name in seen_files:
            fail_with_evidence(f"duplicate artifact filename: {package.name}",
                               evidence)
        seen.add(name)
        seen_files.add(package.name)
        spec = srcinfo_spec(parsed, name, arch=arch)
        evidence["spec"] = spec
        members = output("bsdtar", "-tf", str(package)).splitlines()
        if not members or any(
            path.startswith("/") or ".." in Path(path.removeprefix("./")).parts for path in members
        ):
            fail_with_evidence(f"unsafe archive member path in {package.name}",
                               {**evidence, "members": members})
        # Scan before the spec/member checks: soname-provides backing,
        # root-member types and link targets all need the payload, and
        # an unreadable payload fails closed before anything is signed.
        payload = scan_payload(package)
        if payload is None:
            fail_with_evidence(
                f"could not inspect the payload of {package.name}; refusing "
                "to validate modes/ELF architecture blind", evidence)
        errors = check_artifact_against_spec(
            metadata, spec, package.name,
            payload_files=payload["files"] + payload["links"])
        if errors:
            fail_with_evidence(
                f"artifact does not match the git catalog allowlist: "
                + "; ".join(errors), evidence)
        errors = check_root_members(members, spec, payload)
        if errors:
            fail_with_evidence("; ".join(errors),
                               {**evidence, "members": members})
        errors, link_warnings = check_link_targets(payload, members)
        for message in link_warnings:
            warn(message)
        if errors:
            fail_with_evidence("; ".join(errors), evidence)
        errors = unsafe_mode_entries(payload, expected, name)
        if errors:
            fail_with_evidence(
                f"unsafe member modes in {package.name}: " + "; ".join(errors),
                {**evidence, "modes": payload.get("modes", []),
                 "special": payload.get("special", [])})
        facts = inspect_elfs(payload)
        enforce_elf_architecture(package, payload, facts, arch)
        report_missing_libraries(package, payload, facts)
        report_desktop_entries(package, payload)
        report_license(package, payload, metadata)
        report_namcap(package)
        dependencies = list(metadata.get("depend", []))
        if check_dependencies and dependencies:
            verify_dependencies(dependencies)
        subprocess.run(["zstd", "-t", str(package)], check=True, capture_output=True)
        if not has_tool("pacman"):
            raise SystemExit(f"pacman is not installed; cannot inspect metadata of {package.name}")
        output("pacman", "-Qip", str(package))
    if not seen:
        raise SystemExit("no package artifacts were validated")
    missing = sorted(set(catalog_specs) - seen)
    if missing:
        # A partial split build must not silently drop members at publish;
        # removing a member means removing it from .SRCINFO, after which
        # deletion propagation removes it from the repository.
        fail_with_evidence(
            f"pkgbase {expected} validated only {sorted(seen)}; split "
            f"member(s) {missing} declared in .SRCINFO are missing",
            {"expected_pkgbase": expected, "catalog": catalog_specs,
             "validated": sorted(seen), "missing": missing})


if __name__ == "__main__":
    main()
