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
would live in the signed repository forever.  If the sentinel name
collides with a real catalog entry the deletion is blocked: that exits
non-zero with an evidence bundle, never green-with-zombie.

Exit codes: 0 matrix emitted; 1 catalog/status rejected (evidence
bundle on stderr); 2 usage error, paired-recipe mismatch, or blocked
deletion (evidence bundle on stderr).
"""
import json
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_gate  # noqa: E402
import catalog as catalog_module  # noqa: E402
import catalog_allowlist  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
FALSE_VALUES = frozenset({"false", "0", "no", "off", ""})


def _validate_entries(entries):
    """Published status entries must be a list of objects or None."""
    if entries is None:
        return None
    if not isinstance(entries, list):
        raise ValueError(
            f"malformed published status: packages is "
            f"{type(entries).__name__}, not a list")
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(
                f"malformed published status: entry {index} is "
                f"{type(entry).__name__}, not an object")
        for field in ("pkgbase", "name"):
            if field in entry and not isinstance(entry[field], str):
                raise ValueError(
                    f"malformed published status: entry {index} {field} "
                    f"is {type(entry[field]).__name__}, not a string")
    return entries


def _validate_catalog_entries(catalog_entries):
    if not isinstance(catalog_entries, list):
        raise ValueError("catalog did not return a list")
    for index, item in enumerate(catalog_entries):
        if not isinstance(item, dict) or not isinstance(item.get("pkgbase"), str):
            raise ValueError(f"malformed catalog entry {index}: {item!r}")
    return catalog_entries


def deletion_sentinel(entries, catalog_entries, allowlist):
    """Sentinel matrix entry when only a catalog deletion is pending.

    Returns ``(sentinel_or_None, stale)``; ``stale`` non-empty with a
    None sentinel means the deletion is blocked by a sentinel-name
    collision and the caller must fail closed.
    """
    _validate_entries(entries)
    _validate_catalog_entries(catalog_entries)
    if not isinstance(allowlist, dict) or not isinstance(
            allowlist.get("pkgnames"), dict):
        raise ValueError("malformed catalog allowlist")
    stale = catalog_allowlist.deletion_pending(entries or [], allowlist)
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
                     indent=2, sort_keys=True, default=str), file=sys.stderr)
    print("EVIDENCE_BUNDLE_END", file=sys.stderr)


def _parse_args(argv):
    if len(argv) not in (1, 2):
        raise ValueError("usage: build-matrix.py BASE_URL [FORCE]")
    base_url = argv[0].strip()
    parsed = urllib.parse.urlparse(base_url)
    loopback = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if not base_url or any(c.isspace() for c in base_url) \
            or parsed.query or parsed.fragment or parsed.username \
            or not parsed.hostname \
            or not (parsed.scheme == "https"
                    or (parsed.scheme == "http" and loopback)):
        raise ValueError(
            f"BASE_URL must be an https URL (http only for loopback), "
            f"got {argv[0]!r}")
    force = False
    if len(argv) == 2:
        value = argv[1].strip().lower()
        if value in TRUE_VALUES:
            force = True
        elif value not in FALSE_VALUES:
            raise ValueError(
                f"FORCE must be true/false, got {argv[1]!r}; a typo must "
                "not silently mean 'not forced'")
    return base_url.rstrip("/"), force


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        base_url, force = _parse_args(argv)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(f"build-matrix: force={str(force).lower()} base_url={base_url!r}",
          file=sys.stderr)
    try:
        mismatch = build_gate.paired_recipe_mismatch()
        if mismatch:
            _evidence("reject", error=mismatch,
                      fix="bump both paired recipes together; nothing builds "
                          "until the pair matches")
            return 2
        catalog_entries = _validate_catalog_entries(catalog_module.catalog())
        allowlist = catalog_allowlist.load_catalog(ROOT)
        # Published entries are read even when forced: force decides
        # rebuilds, it must not blind the deletion check.
        try:
            entries = _validate_entries(build_gate.published_entries(base_url))
        except Exception as error:
            if not force:
                raise
            _evidence("force-without-status",
                      error=f"{type(error).__name__}: {error}",
                      fix="forced rebuild proceeds; deletion propagation "
                          "is left to the publish planner's status read")
            entries = None
        unpublished = entries is None and not force
        include = []
        for item in catalog_entries:
            if force:
                needed, reason = True, "forced"
            elif unpublished:
                needed, reason = True, "repository has not been published yet"
            else:
                needed, reason = build_gate.needs_build(
                    item["pkgbase"], base_url, force=False, entries=entries)
            print(f"{item['pkgbase']!r}: {reason}", file=sys.stderr)
            if needed:
                include.append(item)
        if entries:
            sentinel, stale = deletion_sentinel(
                entries, catalog_entries, allowlist)
            if stale and not include:
                _evidence("publish-deletion" if sentinel else "blocked",
                          stale_published=stale,
                          catalog_pkgnames=sorted(allowlist["pkgnames"]),
                          sentinel=sentinel,
                          fix=None if sentinel else
                          f"rename the catalog package colliding with the "
                          f"reserved sentinel {catalog_allowlist.SENTINEL_PKGBASE!r}; "
                          "the stale published package cannot be removed "
                          "until the collision is gone")
                if not sentinel:
                    print("catalog deletion is blocked by a sentinel-name "
                          "collision; failing closed", file=sys.stderr)
                    return 2
                print("catalog deletion pending; emitting sentinel job so "
                      "publish can repo-remove: "
                      + ", ".join(repr(item.get("name")) for item in stale),
                      file=sys.stderr)
                include.append(sentinel)
            elif stale:
                _evidence("publish-deletion-with-builds",
                          stale_published=stale, sentinel=None)
    except Exception as error:  # malformed status must evidence, not traceback
        _evidence("reject", error=f"{type(error).__name__}: {error}",
                  fix="fix the catalog/status named in the error; the "
                      "matrix fails closed instead of guessing")
        return 1
    print(f"building {len(include)} package(s): "
          + ", ".join(repr(item["pkgbase"]) for item in include),
          file=sys.stderr)
    print(json.dumps({"include": include}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
