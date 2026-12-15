#!/usr/bin/env python3
"""Emit the build matrix, containing only packages that need a build.

Without this the matrix is the whole catalog, so every push creates one job per
package that mostly prints "recipe is unchanged; skipping" and exits. Filtering
here means the Actions list shows only real work.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_gate  # noqa: E402
import catalog as catalog_module  # noqa: E402


def main():
    base_url = sys.argv[1] if len(sys.argv) > 1 else ""
    force = len(sys.argv) > 2 and sys.argv[2].lower() == "true"
    include = []
    entries = None if force else build_gate.published_entries(base_url)
    unpublished = entries is None
    for item in catalog_module.catalog():
        if unpublished:
            needed, reason = True, "repository has not been published yet"
        else:
            needed, reason = build_gate.needs_build(item["pkgbase"], base_url, force=force, entries=entries)
        # stdout carries the JSON alone; the caller captures it verbatim.
        print(f'{item["pkgbase"]}: {reason}', file=sys.stderr)
        if needed:
            include.append(item)
    print(f"building {len(include)} package(s)", file=sys.stderr)
    print(json.dumps({"include": include}))


if __name__ == "__main__":
    main()
