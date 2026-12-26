"""Check the live published repository status for one package.

"Done" means the signed repository database/status actually lists the
package, not that a recipe exists or an old release asset lingers.
Prints the published version and exits 0 when present, exits 1 when the
package is absent, exits 2 when the status cannot be read.
"""
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_BASE = ("https://github.com/TheCalmBoy/arch-binary-repo/releases/"
                "download/repository")


def find_package(status, pkgbase):
    """Return the published entry for pkgbase, or None. Pure."""
    packages = (status or {}).get("packages") or []
    if isinstance(packages, dict):
        packages = list(packages.values())
    for entry in packages:
        if isinstance(entry, dict) and entry.get("pkgbase") == pkgbase:
            return entry
    return None


def fetch_status(base_url=None):
    base = (base_url or os.environ.get("REPO_BASE_URL") or DEFAULT_BASE).rstrip("/")
    request = urllib.request.Request(
        f"{base}/status.json", headers={"User-Agent": "arch-binary-repo-verify/1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or not argv[0].strip():
        raise SystemExit("usage: verify-published.py PKGBASE")
    pkgbase = argv[0].strip()
    try:
        status = fetch_status()
    except (urllib.error.URLError, ValueError, TimeoutError) as error:
        print(f"could not read live repository status: {error}", file=sys.stderr)
        return 2
    entry = find_package(status, pkgbase)
    if entry is None:
        print(f"{pkgbase} is not in the live repository status", file=sys.stderr)
        return 1
    print(entry.get("version") or "published")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
