"""Skip a build when every output from a recipe is already current.

Kept as a per-job safety net; the matrix is already filtered by build-matrix.py,
so this normally just confirms the decision.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_gate  # noqa: E402


def main():
    if len(sys.argv) < 4:
        raise SystemExit("usage: should-build.py PKGBASE BASE_URL FORCE")
    pkgbase, base_url, force = sys.argv[1:4]
    needed, reason = build_gate.needs_build(pkgbase, base_url, force=force.lower() == "true")
    if not needed:
        print(f"{pkgbase}: recipe is unchanged; skipping")
        raise SystemExit(1)
    print(f"{pkgbase}: {reason}; building")


if __name__ == "__main__":
    main()
