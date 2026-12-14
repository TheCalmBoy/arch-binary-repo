#!/usr/bin/env python3
"""Repair known, deterministic build failures in an imported recipe.

Every repair is narrow, logged and reviewable: it edits the recipe in the
package directory so the pull request documents what changed and why. Nothing
here guesses; an unknown failure signature returns repaired=false.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rationale as why  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OPTIONS_LINE = re.compile(r"(?m)^options=\((.*)\)[ \t]*$")
MAKEDEPENDS_LINE = re.compile(r"(?m)^makedepends=\((.*)\)[ \t]*$")
ARCH_LINE = re.compile(r"(?m)^arch=\([^\n]*\)$")
PKGREL_LINE = re.compile(r"(?m)^pkgrel=[^\n]*$")
SRCINFO_OPTIONS = re.compile(r"(?m)^\toptions = .*$")

REPAIRS = (
    (
        ("disallowed LTO section", "lto1: fatal error", "failed to merge target specific data"),
        "option",
        "!lto",
        "the toolchain cannot link objects built with LTO (Go cgo rejects "
        ".gnu.debuglto_ sections); this package must build without LTO",
    ),
    (
        ("Backend 'setuptools.build_meta' is not available", "No module named 'setuptools'"),
        "makedepends",
        "python-setuptools",
        "python-build runs with --no-isolation, so the setuptools backend must be "
        "installed; the recipe omits it from makedepends",
    ),
)


def matched_repair(build_log):
    """Return (kind, value, explanation) for the first recognised failure signature."""
    for signatures, kind, value, explanation in REPAIRS:
        if any(signature in build_log for signature in signatures):
            return kind, value, explanation
    return None, "", ""


def _bare_option(item):
    return item.strip("'\"")


def add_build_option(pkgbuild, option):
    """Add an option to the PKGBUILD options array, returning (text, changed)."""
    match = OPTIONS_LINE.search(pkgbuild)
    if match:
        items = match.group(1).split()
        if any(_bare_option(item) == option for item in items):
            return pkgbuild, False
        quoted = any(item.startswith(("'", '"')) for item in items) or not items
        rendered = f"'{option}'" if quoted else option
        replacement = f"options=({' '.join(items + [rendered])})"
        return pkgbuild[: match.start()] + replacement + pkgbuild[match.end() :], True
    for anchor in (ARCH_LINE, PKGREL_LINE):
        match = anchor.search(pkgbuild)
        if match:
            insertion = f"\noptions=('{option}')"
            return pkgbuild[: match.end()] + insertion + pkgbuild[match.end() :], True
    raise ValueError("PKGBUILD has no arch= or pkgrel= line to anchor an options array")


def add_makedepend(pkgbuild, package):
    """Append a build dependency, creating the array when the recipe has none."""
    match = MAKEDEPENDS_LINE.search(pkgbuild)
    if match:
        items = match.group(1).split()
        if any(_bare_option(item) == package for item in items):
            return pkgbuild, False
        quoted = any(item.startswith(("'", '"')) for item in items) or not items
        rendered = f"'{package}'" if quoted else package
        replacement = f"makedepends=({' '.join(items + [rendered])})"
        return pkgbuild[: match.start()] + replacement + pkgbuild[match.end() :], True
    for anchor in (ARCH_LINE, PKGREL_LINE):
        match = anchor.search(pkgbuild)
        if match:
            insertion = f"\nmakedepends=('{package}')"
            return pkgbuild[: match.end()] + insertion + pkgbuild[match.end() :], True
    raise ValueError("PKGBUILD has no arch= or pkgrel= line to anchor makedepends")


def add_srcinfo_makedepend(srcinfo, package):
    if any(line.strip() == f"makedepends = {package}" for line in srcinfo.splitlines()):
        return srcinfo, False
    match = re.search(r"(?m)^\tarch = [^\n]*$", srcinfo)
    if not match:
        raise ValueError(".SRCINFO has no arch field to anchor makedepends")
    return srcinfo[: match.end()] + f"\n\tmakedepends = {package}" + srcinfo[match.end() :], True


def add_srcinfo_option(srcinfo, option):
    """Keep .SRCINFO in step with the PKGBUILD options array."""
    field = f"\toptions = {option}"
    if any(line.strip() == f"options = {option}" for line in srcinfo.splitlines()):
        return srcinfo, False
    match = re.search(r"(?m)^\tarch = [^\n]*$", srcinfo)
    if not match:
        raise ValueError(".SRCINFO has no arch field to anchor options")
    return srcinfo[: match.end()] + "\n" + field + srcinfo[match.end() :], True


def record_rationale(pkgbase, kind, value, explanation):
    """Note the automatic edit next to the recipe, best effort."""
    label = "makedepends" if kind == "makedepends" else "options"
    recorded = {
        "intent": f"The build failed and the log matched a documented signature, so the recipe was edited: {explanation}.",
        "decisions": [{
            "change": f"{label} now includes {value}",
            "reason": explanation,
            "evidence": "the failed build log of this package",
        }],
        "rejected": [{
            "option": "stop and wait for a human",
            "reason": "the signature is documented and the edit is mechanical",
        }],
        "risks": [],
    }
    try:
        recorded = why.validate(recorded)
        path = ROOT / "packages" / pkgbase / why.RATIONALE_NAME
        existing = path.read_text(encoding="utf-8") if path.is_file() else ""
        path.write_text(why.merge(existing, why.render_section(f"automatic repair ({kind}: {value})", recorded)),
                        encoding="utf-8")
    except (OSError, why.RationaleError):
        return


def repair(pkgbase, build_log):
    kind, value, explanation = matched_repair(build_log)
    if not kind:
        return {"repaired": False, "reason": "build failure did not match a known signature"}
    folder = ROOT / "packages" / pkgbase
    pkgbuild_path = folder / "PKGBUILD"
    srcinfo_path = folder / ".SRCINFO"
    if not pkgbuild_path.is_file() or not srcinfo_path.is_file():
        return {"repaired": False, "reason": f"missing recipe files for {pkgbase}"}
    if kind == "option":
        pkgbuild, changed_build = add_build_option(pkgbuild_path.read_text(encoding="utf-8"), value)
        srcinfo, changed_srcinfo = add_srcinfo_option(srcinfo_path.read_text(encoding="utf-8"), value)
    else:
        pkgbuild, changed_build = add_makedepend(pkgbuild_path.read_text(encoding="utf-8"), value)
        srcinfo, changed_srcinfo = add_srcinfo_makedepend(srcinfo_path.read_text(encoding="utf-8"), value)
    if not changed_build and not changed_srcinfo:
        return {"repaired": False, "reason": f"{value} was already set; this failure needs a human"}
    pkgbuild_path.write_text(pkgbuild, encoding="utf-8")
    srcinfo_path.write_text(srcinfo, encoding="utf-8")
    record_rationale(pkgbase, kind, value, explanation)
    return {"repaired": True, "kind": kind, "value": value, "reason": explanation}


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: repair-build-failure.py PKGBASE BUILD_LOG")
    pkgbase, log_path = sys.argv[1], Path(sys.argv[2])
    if not re.fullmatch(r"[A-Za-z0-9@._+-]{1,64}", pkgbase):
        raise SystemExit("invalid pkgbase")
    try:
        build_log = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise SystemExit(f"cannot read build log: {error}") from error
    result = repair(pkgbase, build_log)
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["repaired"] else 1)


if __name__ == "__main__":
    main()
