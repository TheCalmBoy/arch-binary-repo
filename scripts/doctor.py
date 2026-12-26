#!/usr/bin/env python3
"""One-command local validation of the package catalog.

Read-only. Checks every packages/<pkg>/ folder:
- catalog shape: PKGBUILD, .SRCINFO, package.toml present and parseable
- package.toml schema: pkgbase matches the folder, known enum values
- updater coordinates: a github_release package must carry the full
  deterministic-updater coordinates (github_repo, release_asset,
  release_version_format, checksum_asset, srcinfo_source) OR an
  explicit updater_opt_out with a reason. Neither = frozen package
  (error). An opt-out that still carries release_asset is an error:
  coordinates belong in updater_* fields so no checker version can
  act on an opted-out package.
- PKGBUILD/.SRCINFO identity: pkgbase, pkgver, pkgrel agree
- RATIONALE.md presence (warning) and obvious staleness (warning)
- frozen-package detection: opt-outs and untracked custom sources are
  reported as stale-risk warnings, never silently skipped; git-source
  packages (omniroute-rust/-gui) are tracked outside the release updater
  and are not stale-risk when the PKGBUILD really fetches from git

Exit status is nonzero when any error is found; warnings alone pass.
Use --json for machine-readable output, --root to validate another tree.
"""

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

SOURCES = {"aur", "custom"}
ACQUISITIONS = {"upstream-binary", "aur-recipe", "aur-binary", "aur-source", "github-source", "custom"}
BUILD_METHODS = {"upstream_binary", "source_build"}
SOURCE_ORIGINS = {"github_release", "aur", "git", "local", "unknown"}
VERSION_FORMATS = {"v-strip", "v-dash-to-dot"}
UPDATER_FIELDS = ("github_repo", "release_asset", "release_version_format", "checksum_asset", "srcinfo_source")
ASSIGNMENT = re.compile(r"(?m)^([A-Za-z_][A-Za-z0-9_]*)=([^\s#]+)")
RATIONALE_VERSION = re.compile(r"(?i)\bversion[: ]+v?([0-9][0-9A-Za-z.+-]*)")


def unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def parse_pkgbuild_identity(text):
    """Simple top-level assignments; one level of ${var} substitution."""
    values = {}
    for name, raw in ASSIGNMENT.findall(text):
        values.setdefault(name, unquote(raw))
    for name in ("pkgname", "pkgver", "pkgrel"):
        value = values.get(name, "")
        for var, replacement in list(values.items()):
            value = value.replace("${" + var + "}", replacement).replace("$" + var, replacement)
        values[name] = value
    return values


def parse_srcinfo(text):
    values = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition(" = ")
        if sep:
            values.setdefault(key, value)
    return values


def check_package(folder):
    errors, warnings = [], []
    name = folder.name
    for required in ("PKGBUILD", ".SRCINFO", "package.toml"):
        if not (folder / required).is_file():
            errors.append(f"{name}: missing {required}")
    if errors:
        return errors, warnings, "broken"

    try:
        data = tomllib.loads((folder / "package.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        return [f"{name}: package.toml does not parse: {error}"], warnings, "broken"

    if data.get("pkgbase") != name:
        errors.append(f"{name}: package.toml pkgbase {data.get('pkgbase')!r} != folder name")
    for field, allowed in (("source", SOURCES), ("acquisition", ACQUISITIONS),
                           ("build_method", BUILD_METHODS), ("source_origin", SOURCE_ORIGINS)):
        if field in data and data[field] not in allowed:
            errors.append(f"{name}: package.toml {field}={data[field]!r} not in {sorted(allowed)}")
    if data.get("source") == "aur" and not data.get("aur_pkgbase"):
        errors.append(f"{name}: source=aur but no aur_pkgbase")

    opt_out = data.get("updater_opt_out") is True
    state = "tracked"
    if data.get("source_origin") == "github_release":
        if opt_out:
            state = "stale-risk"
            if not str(data.get("updater_opt_out_reason", "")).strip():
                errors.append(f"{name}: updater_opt_out without updater_opt_out_reason")
            if "release_asset" in data or "checksum_asset" in data:
                errors.append(
                    f"{name}: updater_opt_out but release_asset/checksum_asset present; "
                    "record coordinates as updater_release_asset/updater_checksum_asset "
                    "so no checker version can act on an opted-out package"
                )
            if not data.get("github_repo"):
                errors.append(f"{name}: updater_opt_out without github_repo; the frozen upstream is not even identified")
            warnings.append(f"{name}: stale-risk: automatic updates opted out ({data.get('github_repo', '?')})")
        else:
            missing = [field for field in UPDATER_FIELDS if not data.get(field)]
            if missing:
                state = "frozen"
                errors.append(
                    f"{name}: github_release package missing updater coordinates {missing} "
                    "and no explicit updater_opt_out; it is silently frozen"
                )
            elif data.get("release_version_format") not in VERSION_FORMATS:
                errors.append(
                    f"{name}: release_version_format {data.get('release_version_format')!r} "
                    f"unsupported by check-upstream-releases.py (supports {sorted(VERSION_FORMATS)})"
                )
    elif data.get("source") == "aur":
        state = "tracked"
    elif data.get("source_origin") == "git" and re.search(
            r"(?m)^source=.*(?:git\+|\.git(?:#|['\")\s]))",
            (folder / "PKGBUILD").read_text(encoding="utf-8", errors="replace")):
        # Pinned to a git commit and followed outside the release
        # updater; warning stale-risk here cries wolf on every run.
        state = "tracked"
    elif not data.get("github_repo"):
        state = "stale-risk"
        warnings.append(f"{name}: stale-risk: no updater/AUR tracking coordinates (source_origin={data.get('source_origin', '?')})")

    pkgbuild = parse_pkgbuild_identity((folder / "PKGBUILD").read_text(encoding="utf-8"))
    srcinfo = parse_srcinfo((folder / ".SRCINFO").read_text(encoding="utf-8"))
    if srcinfo.get("pkgbase") != name:
        errors.append(f"{name}: .SRCINFO pkgbase {srcinfo.get('pkgbase')!r} != folder name")
    for field in ("pkgver", "pkgrel"):
        if not pkgbuild.get(field) or "$" in pkgbuild[field]:
            warnings.append(f"{name}: PKGBUILD {field} is not a simple assignment; identity not verified")
        elif pkgbuild[field] != srcinfo.get(field):
            errors.append(f"{name}: PKGBUILD {field}={pkgbuild[field]} != .SRCINFO {field}={srcinfo.get(field)}")

    rationale = folder / "RATIONALE.md"
    if not rationale.is_file():
        warnings.append(f"{name}: no RATIONALE.md")
    else:
        mentioned = RATIONALE_VERSION.findall(rationale.read_text(encoding="utf-8", errors="replace"))
        current = srcinfo.get("pkgver", "")
        stale = [v for v in mentioned if v.rstrip(".") != current]
        if stale and current:
            warnings.append(f"{name}: RATIONALE.md mentions version(s) {stale} but pkgver is {current}; possibly stale")

    return errors, warnings, state


def run(root):
    packages_dir = root / "packages"
    errors, warnings, packages = [], [], []
    if not packages_dir.is_dir():
        return {"ok": False, "errors": [f"no packages/ directory under {root}"], "warnings": [], "packages": []}
    folders = sorted(path for path in packages_dir.iterdir() if path.is_dir())
    if not folders:
        errors.append("packages/ contains no package folders")
    for folder in folders:
        pkg_errors, pkg_warnings, state = check_package(folder)
        errors.extend(pkg_errors)
        warnings.extend(pkg_warnings)
        packages.append({"name": folder.name, "state": state,
                         "errors": pkg_errors, "warnings": pkg_warnings})
    return {"ok": not errors, "package_count": len(folders),
            "errors": errors, "warnings": warnings, "packages": packages}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="repository root to validate (default: this script's repo)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)
    report = run(args.root)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for warning in report["warnings"]:
            print(f"warning: {warning}")
        for error in report["errors"]:
            print(f"error: {error}")
        print(f"doctor: {report.get('package_count', 0)} packages, "
              f"{len(report['errors'])} error(s), {len(report['warnings'])} warning(s) "
              f"-> {'OK' if report['ok'] else 'FAILED'}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
