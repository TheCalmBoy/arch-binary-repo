"""Emit the build matrix, containing only packages that need a build.

Without this the matrix is the whole catalog, so every push creates one job per
package that mostly prints "recipe is unchanged; skipping" and exits. Filtering
here means the Actions list shows only real work.

Deletion propagation: when nothing needs building but the published
status still lists a package that left the catalog, emit one sentinel
job (catalog_allowlist.SENTINEL_PKGBASE).  should-build.py skips it
immediately, which lets the publish job run and repo-remove the zombie
even though zero new packages were built.  Without the sentinel the
workflow's has_packages gate would skip publish and the deleted package
would live in the signed repository forever.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_gate  # noqa: E402
import catalog as catalog_module  # noqa: E402
import catalog_allowlist  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def deletion_sentinel(entries, catalog_entries, allowlist):
    """Sentinel matrix entry when only a catalog deletion is pending."""
    stale = catalog_allowlist.deletion_pending(entries, allowlist)
    if not stale:
        return None, []
    if any(item["pkgbase"] == catalog_allowlist.SENTINEL_PKGBASE
           for item in catalog_entries):
        return None, stale
    return ({"pkgbase": catalog_allowlist.SENTINEL_PKGBASE,
             "source": "custom", "build_method": "upstream_binary",
             "source_origin": "unknown"}, stale)


def _evidence(decision, **fields):
    print("EVIDENCE_BUNDLE_BEGIN", file=sys.stderr)
    print(json.dumps({"schema": "arch-binary/deletion-evidence/v1",
                      "decision": decision, **fields},
                     indent=2, sort_keys=True), file=sys.stderr)
    print("EVIDENCE_BUNDLE_END", file=sys.stderr)


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: build-matrix.py BASE_URL [FORCE]")
    base_url = sys.argv[1]
    force = len(sys.argv) > 2 and sys.argv[2].lower() == "true"
    mismatch = build_gate.paired_recipe_mismatch()
    if mismatch:
        print(f"build-matrix.py: {mismatch}", file=sys.stderr)
        raise SystemExit(2)
    try:
        catalog_entries = catalog_module.catalog()
        allowlist = catalog_allowlist.load_catalog(ROOT)
        include = []
        entries = None if force else build_gate.published_entries(base_url)
        unpublished = entries is None
        for item in catalog_entries:
            if unpublished:
                needed, reason = True, "repository has not been published yet"
            else:
                needed, reason = build_gate.needs_build(
                    item["pkgbase"], base_url, force=force, entries=entries)
            print(f'{item["pkgbase"]}: {reason}', file=sys.stderr)
            if needed:
                include.append(item)
        if not include and entries:
            sentinel, stale = deletion_sentinel(
                entries, catalog_entries, allowlist)
            if stale:
                # Evidence for diagnosis; the decision is already made
                # deterministically above, no model is consulted.
                _evidence("publish-deletion" if sentinel else "blocked",
                          stale_published=stale,
                          catalog_pkgnames=sorted(allowlist["pkgnames"]),
                          sentinel=sentinel)
            if sentinel:
                print("catalog deletion pending; emitting sentinel job so "
                      "publish can repo-remove: "
                      + ", ".join(str(item["name"]) for item in stale),
                      file=sys.stderr)
                include.append(sentinel)
    except (OSError, ValueError, KeyError) as error:
        _evidence("reject", error=f"{type(error).__name__}: {error}",
                  fix="fix the catalog/status named in the error; the "
                      "matrix fails closed instead of guessing")
        raise SystemExit(1)
    print(f"building {len(include)} package(s)", file=sys.stderr)
    print(json.dumps({"include": include}))


if __name__ == "__main__":
    main()
