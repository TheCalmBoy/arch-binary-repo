"""Skip a build when every output from a recipe is already current.

Kept as a per-job safety net; the matrix is already filtered by build-matrix.py,
so this normally just confirms the decision.

Exit codes are the workflow contract: 0 = build, 1 = skip, 2 = error
(fail closed, with an evidence bundle; never a traceback).  The
catalog-deletion sentinel from build-matrix.py always skips: its only
job is to let the publish step run and repo-remove deleted packages.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_gate  # noqa: E402
import catalog_allowlist  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"^[A-Za-z0-9@._+-]+$")


def main():
    if len(sys.argv) < 4:
        raise SystemExit("usage: should-build.py PKGBASE BASE_URL FORCE")
    pkgbase, base_url, force = sys.argv[1:4]
    if pkgbase == catalog_allowlist.SENTINEL_PKGBASE:
        print("catalog deletion pending; no build, publish will "
              "repo-remove the deleted package(s); skipping")
        raise SystemExit(1)
    if not NAME.fullmatch(pkgbase) or \
            not (ROOT / "packages" / pkgbase / ".SRCINFO").is_file():
        print("EVIDENCE_BUNDLE_BEGIN", file=sys.stderr)
        print(json.dumps({
            "schema": "arch-binary/deletion-evidence/v1",
            "decision": "reject",
            "error": f"pkgbase {pkgbase!r} is not in the git catalog",
            "fix": "build only catalog packages; a matrix entry with no "
                   "packages/<pkgbase>/.SRCINFO is never built or signed",
        }, indent=2, sort_keys=True), file=sys.stderr)
        print("EVIDENCE_BUNDLE_END", file=sys.stderr)
        raise SystemExit(2)
    try:
        needed, reason = build_gate.needs_build(
            pkgbase, base_url, force=force.lower() == "true")
    except (OSError, ValueError, KeyError) as error:
        print("EVIDENCE_BUNDLE_BEGIN", file=sys.stderr)
        print(json.dumps({
            "schema": "arch-binary/deletion-evidence/v1",
            "decision": "reject", "pkgbase": pkgbase,
            "error": f"{type(error).__name__}: {error}",
            "fix": "the published status could not be read; failing "
                   "closed instead of guessing whether to build",
        }, indent=2, sort_keys=True), file=sys.stderr)
        print("EVIDENCE_BUNDLE_END", file=sys.stderr)
        raise SystemExit(2)
    if not needed:
        print(f"{pkgbase}: recipe is unchanged; skipping")
        raise SystemExit(1)
    print(f"{pkgbase}: {reason}; building")


if __name__ == "__main__":
    main()
