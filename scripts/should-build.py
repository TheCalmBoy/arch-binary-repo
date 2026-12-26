"""Skip a build when every output from a recipe is already current.

Kept as a per-job safety net; the matrix is already filtered by build-matrix.py,
so this normally just confirms the decision.

Exit codes are the workflow contract: 0 = build, 1 = skip, 2 = error
(fail closed, with an evidence bundle; never a traceback).  Usage errors and
internal failures are 2, never 1: a crash must not alias "recipe unchanged".
The catalog-deletion sentinel from build-matrix.py always skips: its only
job is to let the publish step run and repo-remove deleted packages.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"^[a-z0-9][a-z0-9@._+-]*$")
TRUE_VALUES = {"true", "1", "yes"}
FALSE_VALUES = {"false", "0", "no", ""}


def _evidence(schema, pkgbase, error, fix):
    print("EVIDENCE_BUNDLE_BEGIN", file=sys.stderr)
    print(json.dumps({
        "schema": schema, "decision": "reject", "pkgbase": pkgbase,
        "error": error, "fix": fix,
    }, indent=2, sort_keys=True), file=sys.stderr)
    print("EVIDENCE_BUNDLE_END", file=sys.stderr)


def _redact(text):
    # A base URL may carry userinfo; never echo it into logs/evidence.
    return re.sub(r"://[^/@\s]+@", "://<redacted>@", str(text))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 3:
        print("usage: should-build.py PKGBASE BASE_URL FORCE", file=sys.stderr)
        return 2
    pkgbase, base_url, force_raw = argv
    force_value = force_raw.strip().lower()
    if force_value in TRUE_VALUES:
        force = True
    elif force_value in FALSE_VALUES:
        force = False
    else:
        print(f"invalid FORCE value {force_raw!r}: expected true/false", file=sys.stderr)
        return 2
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import build_gate
        import catalog_allowlist
    except Exception as error:  # import failure is an error, not a skip
        _evidence("arch-binary/should-build-error/v1", pkgbase,
                  f"{type(error).__name__}: {_redact(error)}",
                  "the build gate could not be loaded; failing closed")
        return 2
    if pkgbase == catalog_allowlist.SENTINEL_PKGBASE:
        print("catalog deletion pending; no build, publish will "
              "repo-remove the deleted package(s); skipping")
        return 1
    folder = ROOT / "packages" / pkgbase
    if not NAME.fullmatch(pkgbase) or folder.is_symlink() or \
            not (folder / ".SRCINFO").is_file():
        _evidence("arch-binary/deletion-evidence/v1", pkgbase,
                  f"pkgbase {pkgbase!r} is not in the git catalog",
                  "build only catalog packages; a matrix entry with no "
                  "packages/<pkgbase>/.SRCINFO is never built or signed")
        return 2
    try:
        needed, reason = build_gate.needs_build(pkgbase, base_url, force=force)
    except Exception as error:  # any gate failure fails closed, never skips
        _evidence("arch-binary/should-build-error/v1", pkgbase,
                  f"{type(error).__name__}: {_redact(error)}",
                  "the published status could not be read; failing "
                  "closed instead of guessing whether to build")
        return 2
    reason = " ".join(str(reason).split())
    if not needed:
        print(f"{pkgbase}: recipe is unchanged; skipping")
        return 1
    print(f"{pkgbase}: {reason}; building")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
