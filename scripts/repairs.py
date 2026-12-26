"""Repairs that belong to a recipe, re-applied whenever upstream replaces it.

A repair that only exists in a built artifact dies the next time `sync-aur.py`
copies a fresh snapshot over the recipe, and the package then fails on `main`
until somebody notices. Recording the repair next to the recipe makes it part of
the package instead of part of a build.
"""
import re
import tomllib
from pathlib import Path

import recipe_edits

REPAIRS_NAME = "repairs.toml"
KINDS = ("option", "makedepends", "pytest-ignore")
VALUE = re.compile(r"[A-Za-z0-9!@._+-]{1,64}")
HEADER = (
    "# Repairs this repository applies on top of the upstream recipe.\n"
    "# Re-applied automatically whenever an AUR refresh replaces the recipe.\n"
    "# Remove an entry once upstream carries the same change.\n"
)


class RepairError(ValueError):
    """Raised when a recorded repair is malformed."""


def path(folder):
    return Path(folder) / REPAIRS_NAME


def load(folder):
    """Return the recorded repairs, validating every entry."""
    target = path(folder)
    if not target.is_file() or target.is_symlink():
        return []
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise RepairError(f"cannot read {REPAIRS_NAME}: {error}") from error
    entries = data.get("repair") or []
    if not isinstance(entries, list):
        raise RepairError(f"{REPAIRS_NAME} has an invalid repair list")
    clean = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise RepairError(f"{REPAIRS_NAME} has an invalid repair entry")
        kind, value = entry.get("kind"), entry.get("value")
        if kind not in KINDS:
            raise RepairError(f"unsupported repair kind: {kind!r}")
        if not isinstance(value, str) or not VALUE.fullmatch(value):
            raise RepairError(f"invalid repair value: {value!r}")
        reason = entry.get("reason") or ""
        if not isinstance(reason, str) or len(reason) > 300:
            raise RepairError("repair reason must be a string under 300 characters")
        clean.append({"kind": kind, "value": value, "reason": reason})
    return clean


def record(folder, kind, value, reason=""):
    """Add a repair to the record, idempotently. Returns True when it was new."""
    if kind not in KINDS or not isinstance(value, str) or not VALUE.fullmatch(value):
        raise RepairError(f"cannot record repair {kind}:{value}")
    if not isinstance(reason, str) or len(reason) > 300:
        raise RepairError("repair reason must be a string under 300 characters")
    entries = load(folder)
    if any(entry["kind"] == kind and entry["value"] == value for entry in entries):
        return False
    entries.append({"kind": kind, "value": value, "reason": reason})
    render = [HEADER]
    for entry in entries:
        render.append("\n[[repair]]\n")
        render.append(f'kind = "{entry["kind"]}"\n')
        render.append(f'value = "{entry["value"]}"\n')
        if entry["reason"]:
            render.append(f'reason = {_toml_string(entry["reason"])}\n')
    path(folder).write_text("".join(render), encoding="utf-8")
    return True


def _toml_string(value):
    # Escape control characters too: a raw newline in a reason would write
    # invalid TOML and then hard-fail every future load() of this record.
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    escaped = "".join(char if ord(char) >= 0x20 else f"\\u{ord(char):04X}" for char in escaped)
    return f'"{escaped}"'


def apply(folder):
    """Apply every recorded repair to the recipe, returning what changed."""
    folder = Path(folder)
    pkgbuild_path, srcinfo_path = folder / "PKGBUILD", folder / ".SRCINFO"
    if not pkgbuild_path.is_file() or not srcinfo_path.is_file():
        return []
    pkgbuild = pkgbuild_path.read_text(encoding="utf-8")
    srcinfo = srcinfo_path.read_text(encoding="utf-8")
    applied = []
    for entry in load(folder):
        kind, value = entry["kind"], entry["value"]
        if kind == "option":
            pkgbuild, changed_build = recipe_edits.add_build_option(pkgbuild, value)
            srcinfo, changed_srcinfo = recipe_edits.add_srcinfo_option(srcinfo, value)
        elif kind == "pytest-ignore":
            # check() behaviour only; .SRCINFO carries no such field.
            pkgbuild, changed_build = recipe_edits.add_pytest_ignore(pkgbuild, value)
            changed_srcinfo = False
        else:
            pkgbuild, changed_build = recipe_edits.add_makedepend(pkgbuild, value)
            srcinfo, changed_srcinfo = recipe_edits.add_srcinfo_makedepend(srcinfo, value)
        if changed_build or changed_srcinfo:
            applied.append(f"{kind}:{value}")
    if applied:
        pkgbuild_path.write_text(pkgbuild, encoding="utf-8")
        srcinfo_path.write_text(srcinfo, encoding="utf-8")
    return applied
