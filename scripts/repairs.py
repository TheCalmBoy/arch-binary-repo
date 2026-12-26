"""Repairs that belong to a recipe, re-applied whenever upstream replaces it.

A repair that only exists in a built artifact dies the next time `sync-aur.py`
copies a fresh snapshot over the recipe, and the package then fails on `main`
until somebody notices. Recording the repair next to the recipe makes it part
of the package instead of part of a build.

Symlinked recipe/record files are refused, never followed or silently
treated as absent: `load` returning [] for a symlinked repairs.toml while
`record` wrote through the same link once let a planted link redirect the
write outside the package.  Values are validated per kind, so a nonsense
entry fails at record/load time instead of mid-sync.

Kinds: `option`, `makedepends`, `depends`, `pytest-ignore`, and `overlay`.
An overlay repair names a package-relative path whose local copy lives in
the owned `overlay/` directory (excluded from the AUR snapshot
fingerprint, carried across syncs); applying it copies that file over the
upstream one and points its sha256sums entry (PKGBUILD and .SRCINFO) at
the overlay bytes.  Whenever applying repairs actually changes the
recipe, pkgrel is bumped once, so the repaired recipe never publishes
under upstream's exact version; an upstream that has adopted every repair
(possibly versioned, e.g. `python-setuptools>=68`) changes nothing and
keeps its pkgrel.
"""
import hashlib
import os
import re
import stat
import tempfile
import tomllib
from pathlib import Path

import recipe_edits

REPAIRS_NAME = "repairs.toml"
KINDS = ("option", "makedepends", "depends", "pytest-ignore", "overlay")
OVERLAY_DIR = "overlay"
# An overlay must never replace the recipe itself or our own metadata:
# overlaying PKGBUILD would freeze pkgver/checksums at today's values.
_OVERLAY_REFUSED = {"PKGBUILD", ".SRCINFO", "package.toml", "RATIONALE.md",
                    "repairs.toml", ".snapshot.sha256", ".gitignore"}
VALUE = re.compile(r"[A-Za-z0-9!@._+-]{1,64}")
_KIND_VALUES = {
    "option": re.compile(r"!?[a-z0-9][a-z0-9._+-]{0,63}"),
    "makedepends": re.compile(r"[a-z0-9][a-z0-9@._+-]{0,63}"),
    "depends": re.compile(r"[a-z0-9][a-z0-9@._+-]{0,63}"),
    "pytest-ignore": re.compile(r"test_[A-Za-z0-9_.-]{0,58}\.py"),
    "overlay": re.compile(
        r"[A-Za-z0-9_][A-Za-z0-9._+-]*(?:/[A-Za-z0-9_][A-Za-z0-9._+-]*)*"),
}
MAX_ENTRIES = 64
MAX_BYTES = 64 * 1024
HEADER = (
    "# Repairs this repository applies on top of the upstream recipe.\n"
    "# Re-applied automatically whenever an AUR refresh replaces the recipe.\n"
    "# An overlay entry copies overlay/<value> over the upstream file.\n"
    "# Remove an entry once upstream carries the same change.\n"
)


class RepairError(ValueError):
    """Raised when a recorded repair is malformed."""


def path(folder):
    return Path(folder) / REPAIRS_NAME


def _validate(kind, value):
    if kind not in KINDS:
        raise RepairError(f"unsupported repair kind: {kind!r}")
    if not isinstance(value, str) or not _KIND_VALUES[kind].fullmatch(value) \
            or ".." in value:
        raise RepairError(f"invalid {kind} repair value: {value!r}")
    if kind == "overlay" and (value in _OVERLAY_REFUSED
                              or value.split("/", 1)[0] == OVERLAY_DIR):
        raise RepairError(f"overlay repair must not replace {value!r}")


def _check_contradictions(entries):
    options = {entry["value"] for entry in entries if entry["kind"] == "option"}
    for option in options:
        if not option.startswith("!") and f"!{option}" in options:
            raise RepairError(f"contradictory option repairs: {option} and !{option}")


def load(folder):
    """Return the recorded repairs, validating every entry."""
    folder = Path(folder)
    if folder.is_symlink():
        raise RepairError(f"refusing symlinked package folder: {folder}")
    target = path(folder)
    if target.is_symlink():
        raise RepairError(f"refusing symlinked {REPAIRS_NAME}")
    if not target.exists():
        return []
    if not target.is_file():
        raise RepairError(f"{REPAIRS_NAME} is not a regular file")
    try:
        raw = target.read_bytes()
        if len(raw) > MAX_BYTES:
            raise RepairError(f"{REPAIRS_NAME} exceeds {MAX_BYTES} bytes")
        data = tomllib.loads(raw.decode("utf-8"))
    except RepairError:
        raise
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise RepairError(f"cannot read {REPAIRS_NAME}: {error}") from error
    entries = data.get("repair")
    if entries is None:
        entries = []
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise RepairError(f"{REPAIRS_NAME} has an invalid repair list")
    clean = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"kind", "value", "reason"}:
            raise RepairError(f"{REPAIRS_NAME} has an invalid repair entry")
        kind, value = entry.get("kind"), entry.get("value")
        _validate(kind, value)
        reason = entry.get("reason")
        if reason is None:
            reason = ""
        if not isinstance(reason, str) or len(reason) > 300:
            raise RepairError("repair reason must be a string under 300 characters")
        if any(e["kind"] == kind and e["value"] == value for e in clean):
            raise RepairError(f"duplicate repair entry: {kind}:{value}")
        clean.append({"kind": kind, "value": value, "reason": reason})
    _check_contradictions(clean)
    return clean


def _atomic_write(target, text):
    if target.is_symlink():
        raise RepairError(f"refusing to write through symlink: {target}")
    handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def record(folder, kind, value, reason=""):
    """Add a repair to the record, idempotently. Returns True when it was new."""
    _validate(kind, value)
    if not isinstance(reason, str) or len(reason) > 300:
        raise RepairError("repair reason must be a string under 300 characters")
    entries = load(folder)
    if any(entry["kind"] == kind and entry["value"] == value for entry in entries):
        return False
    entries.append({"kind": kind, "value": value, "reason": reason})
    _check_contradictions(entries)
    render = [HEADER]
    for entry in entries:
        render.append("\n[[repair]]\n")
        render.append(f'kind = "{entry["kind"]}"\n')
        render.append(f'value = "{entry["value"]}"\n')
        if entry["reason"]:
            render.append(f'reason = {_toml_string(entry["reason"])}\n')
    _atomic_write(path(folder), "".join(render))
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



def _atomic_write_bytes(target, data, mode=None):
    if target.is_symlink():
        raise RepairError(f"refusing to write through symlink: {target}")
    handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _checked_path(folder, relative):
    """folder/relative with no symlinked component below folder."""
    current = folder
    for part in relative.split("/"):
        current = current / part
        if current.is_symlink():
            raise RepairError(f"refusing symlinked path in package: {relative}")
    return current


def _overlay_write(folder, value):
    """(destination, data, mode, changed) for one overlay repair."""
    source = _checked_path(folder, f"{OVERLAY_DIR}/{value}")
    if not source.is_file():
        raise RepairError(
            f"overlay repair {value}: {OVERLAY_DIR}/{value} is missing; "
            "the recorded local file must travel with the recipe")
    data = source.read_bytes()
    destination = _checked_path(folder, value)
    if destination.exists() and not destination.is_file():
        raise RepairError(f"overlay repair {value}: destination is not a regular file")
    changed = not destination.is_file() or destination.read_bytes() != data
    mode = stat.S_IMODE(source.stat().st_mode)
    return destination, data, mode, changed


def apply(folder):
    """Apply every recorded repair to the recipe, returning what changed.

    A missing or symlinked recipe is an error, not a silent no-op: the
    caller must not proceed believing the repairs landed.  Applying is
    idempotent: a recipe that already carries every repair (including
    via a versioned upstream entry such as `python-setuptools>=68`)
    returns [] and keeps its pkgrel.
    """
    folder = Path(folder)
    if folder.is_symlink():
        raise RepairError(f"refusing symlinked package folder: {folder}")
    entries = load(folder)
    if not entries:
        return []
    pkgbuild_path, srcinfo_path = folder / "PKGBUILD", folder / ".SRCINFO"
    for target in (pkgbuild_path, srcinfo_path):
        if target.is_symlink() or not target.is_file():
            raise RepairError(f"cannot apply repairs: {target.name} missing or symlinked")
    pkgbuild = pkgbuild_path.read_text(encoding="utf-8")
    srcinfo = srcinfo_path.read_text(encoding="utf-8")
    original_pkgbuild, original_srcinfo = pkgbuild, srcinfo
    applied, overlay_writes = [], []
    for entry in entries:
        kind, value = entry["kind"], entry["value"]
        if kind == "option":
            pkgbuild, changed_build = recipe_edits.add_build_option(pkgbuild, value)
            srcinfo, changed_srcinfo = recipe_edits.add_srcinfo_option(srcinfo, value)
        elif kind == "pytest-ignore":
            # check() behaviour only; .SRCINFO carries no such field.
            pkgbuild, changed_build = recipe_edits.add_pytest_ignore(pkgbuild, value)
            changed_srcinfo = False
        elif kind == "overlay":
            destination, data, mode, changed_file = _overlay_write(folder, value)
            digest = hashlib.sha256(data).hexdigest()
            try:
                pkgbuild, srcinfo, matched, changed_sha = \
                    recipe_edits.set_sha256sum_for_source(
                        pkgbuild, srcinfo, value.rsplit("/", 1)[-1], digest)
            except ValueError as error:
                raise RepairError(f"overlay repair {value}: {error}") from error
            if not matched and value.endswith(".install"):
                # An .install overlay that no source entry checksums would
                # ship unverified (or not at all if upstream renamed it).
                raise RepairError(
                    f"overlay repair {value}: PKGBUILD source does not list "
                    f"{value.rsplit('/', 1)[-1]}; refusing to ship it unchecksummed")
            if changed_file:
                overlay_writes.append((destination, data, mode))
            changed_build = changed_file or changed_sha
            changed_srcinfo = changed_sha
        elif kind == "depends":
            pkgbuild, changed_build = recipe_edits.add_depend(pkgbuild, value)
            srcinfo, changed_srcinfo = recipe_edits.add_srcinfo_depend(srcinfo, value)
        else:
            pkgbuild, changed_build = recipe_edits.add_makedepend(pkgbuild, value)
            srcinfo, changed_srcinfo = recipe_edits.add_srcinfo_makedepend(srcinfo, value)
        if changed_build or changed_srcinfo:
            applied.append(f"{kind}:{value}")
    # Verify the effective recipe really carries every repair before writing.
    # Versioned entries satisfy a bare repair (python-setuptools>=68 is
    # python-setuptools), matching how the array adder treats adoption.
    for entry in entries:
        kind, value = entry["kind"], entry["value"]
        if kind == "option" and value not in recipe_edits.effective_array(pkgbuild, "options"):
            raise RepairError(f"option repair did not take effect: {value}")
        if kind in ("makedepends", "depends"):
            effective = recipe_edits.effective_array(pkgbuild, kind)
            if value not in {recipe_edits.bare_package_name(token) for token in effective}:
                raise RepairError(f"{kind} repair did not take effect: {value}")
    if applied:
        # The recipe now differs from upstream at the same pkgver; bump
        # pkgrel once so it cannot publish as upstream's exact version.
        # On a fresh upstream tree this preserves the local bump
        # (upstream 1 -> repaired 2); on an already-repaired tree
        # `applied` is empty, so daily syncs never ratchet pkgrel.
        try:
            pkgbuild, srcinfo, old_rel, new_rel = recipe_edits.bump_pkgrel(pkgbuild, srcinfo)
        except ValueError as error:
            raise RepairError(str(error)) from error
        applied.append(f"pkgrel:{old_rel}->{new_rel}")
    for destination, data, mode in overlay_writes:
        destination.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(destination, data, mode)
    if pkgbuild != original_pkgbuild:
        _atomic_write(pkgbuild_path, pkgbuild)
    if srcinfo != original_srcinfo:
        _atomic_write(srcinfo_path, srcinfo)
    return applied
