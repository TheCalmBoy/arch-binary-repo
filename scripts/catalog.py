"""Read and validate the package catalog.

The catalog is the signing allowlist: .SRCINFO identity (pkgbase,
pkgnames, version, arch, declared relations) is parsed and validated by
catalog_allowlist.py here, at matrix time, so a malformed catalog fails
deterministically before anything is built or signed.  package.toml is
schema-checked (unknown keys, wrong types and incoherent field
combinations are rejected, never defaulted past a typo), provenance is
cross-checked against the recipe, and PKGBUILD identity/source/checksum
fields must match .SRCINFO exactly.  No human review is involved; the
machine gate plus the evidence bundle is the control.
"""

import json
import os
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from catalog_allowlist import (  # noqa: E402
    CATALOG_FILES, SENTINEL_PKGBASE, parse_srcinfo, spec_for)
from package_metadata import (  # noqa: E402
    enforce_naming, parse_assignments, resolve_provenance)

PACKAGES = ROOT / "packages"
NAME = re.compile(r"^(?![a-z0-9@._+-]*\.\.)[a-z0-9][a-z0-9@._+-]*$")
GITHUB_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
CHECKSUM_FIELD = re.compile(
    r"^(md5|sha1|sha224|sha256|sha384|sha512|b2)sums(_[a-z0-9_]+)?$")
SOURCE_FIELD = re.compile(r"^source(_[a-z0-9_]+)?$")

# package.toml schema: every key the automation understands, with its
# type.  Anything else is a typo that must fail here, not a default.
STRING_KEYS = frozenset({
    "pkgbase", "source", "aur_pkgbase", "acquisition", "build_method",
    "source_origin", "github_repo", "release_version_format",
    "release_asset", "checksum_asset", "srcinfo_source", "tag_variable",
    "tag_variable_strip_prefix", "updater_opt_out_reason",
    "updater_release_asset", "updater_release_version_format",
    "updater_checksum_asset", "updater_srcinfo_source",
})
BOOL_KEYS = frozenset({"include_prereleases", "updater_opt_out"})
REQUIRED_KEYS = ("pkgbase", "source", "acquisition", "build_method",
                 "source_origin")
# checksum_asset is optional: absent means the checker uses the SHA-256
# digest GitHub records for the release asset.
RELEASE_KEYS = ("release_version_format", "release_asset", "srcinfo_source")
UPDATER_KEYS = ("updater_release_asset", "updater_release_version_format",
                "updater_checksum_asset", "updater_srcinfo_source")
VERSION_FORMATS = frozenset({"v-strip", "v-dash-to-dot"})
ACQUISITIONS_BY_SOURCE = {
    "aur": frozenset({"aur-recipe", "aur-binary", "aur-source"}),
    "custom": frozenset({"upstream-binary", "github-source", "custom"}),
}


def _validate_descriptor(folder_name, data):
    """Schema + cross-field validation of one package.toml table."""
    if not isinstance(data, dict):
        raise ValueError(f"{folder_name}: package.toml must be a table")
    unknown = sorted(set(data) - STRING_KEYS - BOOL_KEYS)
    if unknown:
        raise ValueError(
            f"{folder_name}: unknown package.toml key(s) {unknown}; "
            "a typo'd key must not fall back to a default")
    missing = [key for key in REQUIRED_KEYS if key not in data]
    if missing:
        raise ValueError(f"{folder_name}: package.toml is missing {missing}")
    for key, value in data.items():
        if key in BOOL_KEYS:
            if not isinstance(value, bool):
                raise ValueError(f"{folder_name}: {key} must be a boolean, got {value!r}")
        elif not isinstance(value, str) or not value.strip() \
                or len(value) > 2000 or any(ord(c) < 32 for c in value):
            raise ValueError(
                f"{folder_name}: {key} must be a non-empty string, got {value!r}")
    pkgbase, source, acquisition = data["pkgbase"], data["source"], data["acquisition"]
    if folder_name != pkgbase or len(pkgbase) > 64 or not NAME.fullmatch(pkgbase):
        raise ValueError(f"{folder_name}: directory and pkgbase must match and be a valid Arch name")
    if pkgbase == SENTINEL_PKGBASE:
        raise ValueError(f"{pkgbase}: name is reserved for the catalog-deletion sentinel")
    if source not in ACQUISITIONS_BY_SOURCE:
        raise ValueError(f"{pkgbase}: source must be 'aur' or 'custom', got {source!r}")
    if acquisition not in ACQUISITIONS_BY_SOURCE[source]:
        raise ValueError(
            f"{pkgbase}: acquisition {acquisition!r} is incoherent with "
            f"source {source!r} (expected one of "
            f"{sorted(ACQUISITIONS_BY_SOURCE[source])})")
    if source == "aur":
        if data.get("aur_pkgbase") != pkgbase:
            raise ValueError(f"{pkgbase}: aur_pkgbase must match pkgbase")
        stray = sorted(set(data) & ({"github_repo", "include_prereleases",
                                     "tag_variable", "tag_variable_strip_prefix",
                                     "updater_opt_out", "updater_opt_out_reason"}
                                    | set(RELEASE_KEYS) | set(UPDATER_KEYS)))
        if stray:
            raise ValueError(f"{pkgbase}: AUR packages must not declare {stray}")
    elif "aur_pkgbase" in data:
        raise ValueError(f"{pkgbase}: custom packages must not declare aur_pkgbase")
    if acquisition == "custom":
        stray = sorted(set(data) & ({"github_repo", "include_prereleases",
                                     "tag_variable", "tag_variable_strip_prefix",
                                     "updater_opt_out", "updater_opt_out_reason"}
                                    | set(RELEASE_KEYS) | set(UPDATER_KEYS)))
        if stray:
            raise ValueError(f"{pkgbase}: custom acquisition must not declare {stray}")
    if "github_repo" in data and not GITHUB_REPO.fullmatch(data["github_repo"]):
        raise ValueError(f"{pkgbase}: github_repo must be owner/repo, got {data['github_repo']!r}")
    if acquisition == "github-source" and "github_repo" not in data:
        raise ValueError(f"{pkgbase}: github-source requires github_repo")
    release_present = [key for key in RELEASE_KEYS if key in data]
    if release_present and len(release_present) != len(RELEASE_KEYS):
        raise ValueError(
            f"{pkgbase}: release tracking is all-or-none; present "
            f"{release_present}, missing "
            f"{[key for key in RELEASE_KEYS if key not in data]}")
    if release_present:
        if "github_repo" not in data:
            raise ValueError(f"{pkgbase}: release tracking requires github_repo")
        if data["release_version_format"] not in VERSION_FORMATS:
            raise ValueError(
                f"{pkgbase}: unsupported release_version_format "
                f"{data['release_version_format']!r}")
        expected = f"https://github.com/{data['github_repo']}/releases/download/"
        if expected not in data["srcinfo_source"]:
            raise ValueError(
                f"{pkgbase}: srcinfo_source must point at {expected}...")
    if ("tag_variable" in data) != ("tag_variable_strip_prefix" in data):
        raise ValueError(f"{pkgbase}: tag_variable and tag_variable_strip_prefix go together")
    if "tag_variable" in data and not release_present:
        raise ValueError(f"{pkgbase}: tag_variable requires release tracking")
    if "include_prereleases" in data and not release_present \
            and not data.get("updater_opt_out"):
        raise ValueError(f"{pkgbase}: include_prereleases requires release tracking")
    opt_out = data.get("updater_opt_out")
    if opt_out:
        if release_present:
            raise ValueError(f"{pkgbase}: updater_opt_out contradicts release tracking")
        if not data.get("updater_opt_out_reason"):
            raise ValueError(f"{pkgbase}: updater_opt_out requires updater_opt_out_reason")
        for key in ("updater_release_asset", "updater_srcinfo_source"):
            if key not in data:
                raise ValueError(f"{pkgbase}: updater_opt_out requires {key} for re-enabling")
        if "github_repo" not in data:
            raise ValueError(f"{pkgbase}: updater_opt_out requires github_repo")
        fmt = data.get("updater_release_version_format")
        if fmt is not None and fmt not in VERSION_FORMATS:
            raise ValueError(f"{pkgbase}: unsupported updater_release_version_format {fmt!r}")
        expected = f"https://github.com/{data['github_repo']}/releases/download/"
        if expected not in data["updater_srcinfo_source"]:
            raise ValueError(f"{pkgbase}: updater_srcinfo_source must point at {expected}...")
    elif any(key in data for key in UPDATER_KEYS + ("updater_opt_out_reason",)):
        raise ValueError(f"{pkgbase}: updater_* fields require updater_opt_out = true")
    return pkgbase, source, acquisition


def _cross_check_identity(pkgbase, recipe_text, parsed):
    """PKGBUILD identity/source/checksums must equal .SRCINFO exactly."""
    _assignments, env = parse_assignments(recipe_text)

    def scalar(name):
        value = env.get(name)
        if isinstance(value, list):
            return value[0] if value else None
        return value

    def listing(name):
        value = env.get(name)
        if value is None:
            return None
        return value if isinstance(value, list) else [value]

    global_section = parsed["global"]
    pkgnames = listing("pkgname")
    if not pkgnames or any(not isinstance(name, str) or not NAME.fullmatch(name)
                           for name in pkgnames):
        raise ValueError(f"{pkgbase}: PKGBUILD pkgname is missing or unexpandable: {pkgnames!r}")
    if pkgnames != list(parsed["packages"]):
        raise ValueError(
            f"{pkgbase}: PKGBUILD pkgname {pkgnames} does not match "
            f".SRCINFO pkgname {list(parsed['packages'])}")
    recipe_base = scalar("pkgbase") or pkgnames[0]
    if recipe_base != parsed["pkgbase"]:
        raise ValueError(
            f"{pkgbase}: PKGBUILD pkgbase {recipe_base!r} does not match "
            f".SRCINFO pkgbase {parsed['pkgbase']!r}")
    for field in ("pkgver", "pkgrel", "epoch"):
        recipe_value = scalar(field)
        srcinfo_values = global_section.get(field) or []
        srcinfo_value = srcinfo_values[0] if srcinfo_values else None
        if field == "epoch" and recipe_value in (None, "0") \
                and srcinfo_value in (None, "0"):
            continue
        if recipe_value is None or recipe_value != srcinfo_value:
            raise ValueError(
                f"{pkgbase}: PKGBUILD {field} {recipe_value!r} does not "
                f"match .SRCINFO {field} {srcinfo_value!r}; regenerate .SRCINFO")
    recipe_arch = listing("arch")
    srcinfo_arch = global_section.get("arch") or []
    if not recipe_arch or sorted(recipe_arch) != sorted(srcinfo_arch):
        raise ValueError(
            f"{pkgbase}: PKGBUILD arch {recipe_arch} does not match "
            f".SRCINFO arch {srcinfo_arch}")
    def checked(name):
        return bool(SOURCE_FIELD.match(name) or CHECKSUM_FIELD.match(name)
                    or name == "makedepends" or name.startswith("makedepends_")
                    or name == "checkdepends" or name.startswith("checkdepends_"))
    fields = {name for name in env if checked(name)}
    fields |= {name for name in global_section if checked(name)}
    for field in sorted(fields):
        recipe_values = listing(field)
        srcinfo_values = global_section.get(field)
        if recipe_values is None or srcinfo_values is None \
                or recipe_values != srcinfo_values:
            raise ValueError(
                f"{pkgbase}: PKGBUILD {field} {recipe_values!r} does not "
                f"match .SRCINFO {field} {srcinfo_values!r}; regenerate .SRCINFO")


def catalog(packages_dir=None):
    packages_dir = Path(packages_dir) if packages_dir is not None else PACKAGES
    if not packages_dir.is_dir():
        raise ValueError(f"catalog directory is missing: {packages_dir}")
    result, errors = [], []
    package_names, package_bases = set(), set()
    folders = []
    for folder in sorted(packages_dir.iterdir()):
        if folder.is_symlink():
            errors.append(f"package directory symlinks are not allowed: {folder.name}")
        elif not folder.is_dir():
            if folder.name not in CATALOG_FILES:
                errors.append(
                    f"packages/{folder.name} is a file, not a package directory")
        else:
            folders.append(folder)
    if not folders and not errors:
        # Deleting the last package(s) is legitimate only with the
        # same explicit allowance the planner/retention require: the
        # committed mass-deletion token naming the removals, or the
        # operator env.  Without it an empty catalog is a wipe.
        token = packages_dir / ".allow-mass-deletion"
        token_names = set()
        if token.is_file() and not token.is_symlink():
            try:
                token_names = {line.strip() for line in
                               token.read_text(encoding="utf-8").splitlines()
                               if line.strip()
                               and not line.strip().startswith("#")}
            except (OSError, UnicodeDecodeError):
                token_names = set()
        if not token_names and \
                os.environ.get("ARCH_REPO_ALLOW_MASS_DELETION") != "1":
            errors.append(
                "catalog is empty; refusing to emit an empty signing "
                "matrix (commit packages/.allow-mass-deletion naming "
                "every removed package, or set "
                "ARCH_REPO_ALLOW_MASS_DELETION=1, to delete the last "
                "package deliberately)")
    for folder in folders:
        try:
            descriptor = folder / "package.toml"
            recipe = folder / "PKGBUILD"
            srcinfo = folder / ".SRCINFO"
            if any(path.is_symlink() for path in folder.rglob("*")):
                raise ValueError(f"{folder.name}: symlinks are not allowed in package recipes")
            if not descriptor.is_file() or not recipe.is_file() or not srcinfo.is_file():
                raise ValueError(f"{folder.name}: package.toml, PKGBUILD, and .SRCINFO are required")
            try:
                data = tomllib.loads(descriptor.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
                raise ValueError(f"{folder.name}: package.toml is not valid TOML: {error}")
            pkgbase, source, _acquisition = _validate_descriptor(folder.name, data)
            if pkgbase in package_bases:
                raise ValueError(f"{pkgbase}: duplicate pkgbase in catalog")
            package_bases.add(pkgbase)
            recipe_text = recipe.read_text(encoding="utf-8")
            parsed = parse_srcinfo(srcinfo.read_text(encoding="utf-8"),
                                   source=f"packages/{pkgbase}/.SRCINFO")
            if parsed["pkgbase"] != pkgbase:
                raise ValueError(f"{pkgbase}: .SRCINFO pkgbase does not match package.toml")
            _cross_check_identity(pkgbase, recipe_text, parsed)
            for name in parsed["packages"]:
                if name in package_names or (name in package_bases and name != pkgbase):
                    raise ValueError(f"{pkgbase}: pkgname must be unique across the catalog: {name!r}")
                package_names.add(name)
                spec = spec_for(parsed, name)
                if not {"x86_64", "any"}.intersection(spec["arch"]):
                    raise ValueError(
                        f"{name}: arch {spec['arch']} contains neither x86_64 nor "
                        "any; this repository cannot publish it")
            build_method, source_origin = resolve_provenance(data, recipe_text)
            enforce_naming(build_method, pkgbase)
            result.append({"pkgbase": pkgbase, "source": source,
                           "build_method": build_method,
                           "source_origin": source_origin})
        except (OSError, UnicodeDecodeError, ValueError) as error:
            errors.append(str(error))
    if errors:
        raise ValueError("; ".join(errors))
    return result


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv not in ([], ["matrix"]):
        print("usage: catalog.py [matrix]", file=sys.stderr)
        return 2
    try:
        entries = catalog()
    except (OSError, ValueError) as error:
        print(f"catalog error: {error}", file=sys.stderr)
        return 1
    if argv == ["matrix"]:
        print(json.dumps({"include": entries}, separators=(",", ":")))
    else:
        print(json.dumps(entries, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
