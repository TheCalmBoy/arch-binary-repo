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


_ECHO_LINE = re.compile(r"^\s*(?:#|\+|echo\b|printf\b)")
_ERROR_CONTEXT = re.compile(
    r"(?i)\b(?:error|fatal|failed|failure|traceback|exception|"
    r"ModuleNotFoundError|ImportError|collect2|ld(?:\.lld)?:)")


def _signature_is_failure(lines, index, signature):
    """A signature counts only in failure context, not passing output.

    Bare substring matching repaired recipes when a passing test, an echo,
    or a doc quote merely mentioned the phrase.  The line must carry error
    context itself (or sit in a traceback), and echo/comment/passing lines
    never count.
    """
    line = lines[index]
    if _ECHO_LINE.match(line) or re.search(r"(?i)\b(?:PASSED|passed|OK)\b\s*$", line):
        return False
    if signature.startswith(("No module named", "Backend ")):
        # Python import failures: require the exception name on the line or
        # a traceback in the preceding lines.
        if "ModuleNotFoundError" in line or "ImportError" in line:
            return True
        if signature.startswith("Backend ") and "not available" in line:
            window = lines[max(0, index - 2):index + 2]
            return any(_ERROR_CONTEXT.search(text) for text in window) or any(
                "Traceback" in prior for prior in lines[max(0, index - 15):index])
        return any("Traceback" in prior for prior in lines[max(0, index - 15):index])
    # Toolchain signatures must sit on/near an error line: the Go cgo form
    # puts "Error 1" on the following make line.
    window = lines[max(0, index - 1):index + 2]
    return any(_ERROR_CONTEXT.search(text) for text in window)


def matched_repairs(build_log):
    """Return every recognised (kind, value, explanation), in catalogue order.

    A log can carry two known failures at once (an LTO link error and a
    missing setuptools backend); repairing only the first just buys another
    failed build.
    """
    lines = build_log.splitlines()
    matches = []
    for signatures, kind, value, explanation in REPAIRS:
        if any(signature in line and _signature_is_failure(lines, index, signature)
               for index, line in enumerate(lines) for signature in signatures):
            matches.append((kind, value, explanation))
    return matches


def matched_repair(build_log):
    """Return (kind, value, explanation) for the first recognised failure signature."""
    matches = matched_repairs(build_log)
    return matches[0] if matches else (None, "", "")


def record_rationale(pkgbase, kind, value, explanation):
    """Note the automatic edit next to the recipe; failure propagates."""
    label = {"makedepends": "makedepends", "pytest-ignore": "check() pytest ignore"}.get(kind, "options")
    recorded = {
        "intent": "The build failed with a documented signature, so the recipe "
                  "was edited deterministically (see the decision below).",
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
    recorded = why.validate(recorded)
    path = ROOT / "packages" / pkgbase / why.RATIONALE_NAME
    if path.is_symlink():
        raise OSError(f"refusing symlinked {why.RATIONALE_NAME}")
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    repairs._atomic_write(
        path, why.merge(existing, why.render_section(
            f"automatic repair ({kind}: {value})", recorded)))


_PKGBASE = re.compile(r"[a-z0-9][a-z0-9@._+-]{0,63}")


def repair(pkgbase, build_log):
    if not isinstance(pkgbase, str) or not _PKGBASE.fullmatch(pkgbase):
        return {"repaired": False, "deterministic": True,
                "reason": f"invalid pkgbase {pkgbase!r}; LLM fallback required"}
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
    if folder.is_symlink() or pkgbuild_path.is_symlink() or srcinfo_path.is_symlink() \
            or not pkgbuild_path.is_file() or not srcinfo_path.is_file():
        return {"repaired": False, "deterministic": True, "reason": f"missing recipe files for {pkgbase}"}
    pkgbuild = pkgbuild_path.read_text(encoding="utf-8")
    srcinfo = srcinfo_path.read_text(encoding="utf-8")
    original_pkgbuild, original_srcinfo = pkgbuild, srcinfo
    rationale_path = folder / why.RATIONALE_NAME
    original_rationale = (rationale_path.read_text(encoding="utf-8")
                          if rationale_path.is_file() and not rationale_path.is_symlink()
                          else None)
    repairs_path = repairs.path(folder)
    original_repairs = (repairs_path.read_text(encoding="utf-8")
                        if repairs_path.is_file() and not repairs_path.is_symlink()
                        else None)
    applied = []
    try:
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
    except ValueError as error:
        return {"repaired": False, "deterministic": True,
                "reason": f"deterministic edit refused: {error}; LLM fallback required",
                "log_tail": build_log[-4000:]}
    if not applied:
        values = ", ".join(value for _, value, _ in matches)
        return {
            "repaired": False,
            "deterministic": True,
            "reason": f"{values} already set; deterministic repair exhausted, LLM fallback required",
            "log_tail": build_log[-4000:],
        }
    # Verify the effective recipe before anything is written. Versioned
    # entries satisfy a bare repair (python-setuptools>=68 already
    # provides python-setuptools), matching how the array adder treats
    # adoption and how repairs.py verifies — an exact-string check here
    # sent an already-adopted makedepend to the LLM fallback whenever
    # only the .SRCINFO side still needed the entry.
    for kind, value, _ in applied:
        field = {"option": "options", "makedepends": "makedepends"}.get(kind)
        effective = recipe_edits.effective_array(pkgbuild, field) if field else []
        satisfied = value in effective or (
            kind == "makedepends" and value in {
                recipe_edits.bare_package_name(token) for token in effective})
        if field and not satisfied:
            return {"repaired": False, "deterministic": True,
                    "reason": f"{kind} edit did not take effect; LLM fallback required",
                    "log_tail": build_log[-4000:]}
    try:
        if pkgbuild != original_pkgbuild:
            repairs._atomic_write(pkgbuild_path, pkgbuild)
        if srcinfo != original_srcinfo:
            repairs._atomic_write(srcinfo_path, srcinfo)
        for kind, value, explanation in applied:
            record_rationale(pkgbase, kind, value, explanation)
            repairs.record(folder, kind, value, explanation)
    except (OSError, ValueError) as error:
        # Recording is part of the repair: an unrecorded edit dies on the
        # next AUR refresh.  Roll every file back and fall through to the
        # LLM instead of reporting a repair that will not survive.
        for target, original in ((pkgbuild_path, original_pkgbuild),
                                 (srcinfo_path, original_srcinfo),
                                 (rationale_path, original_rationale),
                                 (repairs_path, original_repairs)):
            try:
                if original is None:
                    if target.is_file() and not target.is_symlink():
                        target.unlink()
                else:
                    repairs._atomic_write(target, original)
            except OSError:
                pass
        return {"repaired": False, "deterministic": True,
                "reason": f"repair recording failed and was rolled back: {error}; "
                          "LLM fallback required",
                "log_tail": build_log[-4000:]}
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
    # Exit codes: 0 repaired, 1 LLM fallback, 2 usage/hard error.  Both
    # non-zero codes route to the fallback in the workflows; 2 keeps a
    # broken invocation distinguishable from a known-unknown failure.
    if len(sys.argv) != 3:
        print("usage: repair-build-failure.py PKGBASE BUILD_LOG", file=sys.stderr)
        raise SystemExit(2)
    pkgbase, log_path = sys.argv[1], Path(sys.argv[2])
    if not _PKGBASE.fullmatch(pkgbase):
        print(json.dumps({"repaired": False, "deterministic": True,
                          "reason": f"invalid pkgbase {pkgbase!r}"}, sort_keys=True))
        raise SystemExit(2)
    try:
        build_log = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        print(json.dumps({"repaired": False, "deterministic": True,
                          "reason": f"cannot read build log: {error}"}, sort_keys=True))
        raise SystemExit(2) from error
    try:
        result = repair(pkgbase, build_log)
    except Exception as error:  # never a bare traceback for the fallback
        print(json.dumps({"repaired": False, "deterministic": True,
                          "reason": f"repair failed: {type(error).__name__}: {error}; "
                                    "LLM fallback required"}, sort_keys=True))
        raise SystemExit(2) from error
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["repaired"] else 1)


if __name__ == "__main__":
    main()
