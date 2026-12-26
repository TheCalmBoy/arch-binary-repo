"""Repair known, deterministic build failures in an imported recipe.

Every repair is narrow and logged: it edits the recipe in the package
directory so the change is committed with the package, never left as an
ephemeral build-time tweak. This deterministic catalogue always runs first;
the LLM is only a fallback for signatures it does not know, and an unknown
failure returns repaired=false with the evidence a fallback needs.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rationale as why  # noqa: E402
import recipe_edits  # noqa: E402
import repairs  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
from recipe_edits import (  # noqa: E402,F401  (re-exported for the tests)
    add_build_option,
    add_makedepend,
    add_srcinfo_makedepend,
    add_srcinfo_option,
)


REPAIRS = (
    (
        ("disallowed LTO section", "lto1: fatal error", "failed to merge target specific data"),
        "option",
        "!lto",
        "the toolchain cannot link objects built with LTO (Go cgo rejects "
        ".gnu.debuglto_ sections); this package must build without LTO",
    ),
    (
        ("No module named 'uuid_extensions'",),
        "pytest-ignore",
        "test_benchmarks.py",
        "the benchmark test imports uuid_extensions, which no Arch or AUR "
        "package provides; ignoring that one file keeps the real tests running",
    ),
    (
        ("Backend 'setuptools.build_meta' is not available", "No module named 'setuptools'"),
        "makedepends",
        "python-setuptools",
        "python-build runs with --no-isolation, so the setuptools backend must be "
        "installed; the recipe omits it from makedepends",
    ),
)


def matched_repairs(build_log):
    """Return every recognised (kind, value, explanation), in catalogue order.

    A log can carry two known failures at once (an LTO link error and a
    missing setuptools backend); repairing only the first just buys another
    failed build.
    """
    return [
        (kind, value, explanation)
        for signatures, kind, value, explanation in REPAIRS
        if any(signature in build_log for signature in signatures)
    ]


def matched_repair(build_log):
    """Return (kind, value, explanation) for the first recognised failure signature."""
    matches = matched_repairs(build_log)
    return matches[0] if matches else (None, "", "")


def record_rationale(pkgbase, kind, value, explanation):
    """Note the automatic edit next to the recipe, best effort."""
    label = {"makedepends": "makedepends", "pytest-ignore": "check() pytest ignore"}.get(kind, "options")
    recorded = {
        "intent": f"The build failed and the log matched a documented signature, so the recipe was edited: {explanation}.",
        "decisions": [{
            "change": f"{label} now includes {value}",
            "reason": explanation,
            "evidence": "the failed build log of this package",
        }],
        "rejected": [{
            "option": "ask the LLM fallback",
            "reason": "the signature is documented and the edit is mechanical; deterministic repairs run first",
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
    matches = matched_repairs(build_log)
    if not matches:
        return {
            "repaired": False,
            "deterministic": True,
            "reason": "build failure did not match a known signature; LLM fallback required",
            "log_tail": build_log[-4000:],
        }
    folder = ROOT / "packages" / pkgbase
    pkgbuild_path = folder / "PKGBUILD"
    srcinfo_path = folder / ".SRCINFO"
    if not pkgbuild_path.is_file() or not srcinfo_path.is_file():
        return {"repaired": False, "deterministic": True, "reason": f"missing recipe files for {pkgbase}"}
    pkgbuild = pkgbuild_path.read_text(encoding="utf-8")
    srcinfo = srcinfo_path.read_text(encoding="utf-8")
    applied = []
    for kind, value, explanation in matches:
        if kind == "option":
            pkgbuild, changed_build = add_build_option(pkgbuild, value)
            srcinfo, changed_srcinfo = add_srcinfo_option(srcinfo, value)
        elif kind == "pytest-ignore":
            pkgbuild, changed_build = recipe_edits.add_pytest_ignore(pkgbuild, value)
            changed_srcinfo = False
        else:
            pkgbuild, changed_build = add_makedepend(pkgbuild, value)
            srcinfo, changed_srcinfo = add_srcinfo_makedepend(srcinfo, value)
        if changed_build or changed_srcinfo:
            applied.append((kind, value, explanation))
    if not applied:
        values = ", ".join(value for _, value, _ in matches)
        return {
            "repaired": False,
            "deterministic": True,
            "reason": f"{values} already set; deterministic repair exhausted, LLM fallback required",
            "log_tail": build_log[-4000:],
        }
    pkgbuild_path.write_text(pkgbuild, encoding="utf-8")
    srcinfo_path.write_text(srcinfo, encoding="utf-8")
    for kind, value, explanation in applied:
        record_rationale(pkgbase, kind, value, explanation)
        try:
            repairs.record(folder, kind, value, explanation)
        except (OSError, repairs.RepairError):
            pass
    kind, value, explanation = applied[0]
    return {
        "repaired": True,
        "deterministic": True,
        "kind": kind,
        "value": value,
        "reason": explanation,
        "repairs": [{"kind": k, "value": v, "reason": e} for k, v, e in applied],
    }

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
