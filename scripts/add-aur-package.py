"""Import an AUR recipe without executing it.

The package is assembled in a staging directory beside its destination and
renamed into place only when complete (recipe, lock, descriptor, ignore
check).  A failure part-way used to leave `packages/<pkgbase>/` behind, and
every rerun then died on "already exists" — a permanent wedge in a
no-human-review repo.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from aur_snapshot import OWNED_FILES, snapshot_fingerprint, unignore, write_lock  # noqa: E402
from package_metadata import detect_build_method, detect_source_origin  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"^[a-z0-9][a-z0-9@._+-]*$")


def _snapshot_files(checkout):
    """Relative path -> bytes for the importable snapshot, symlinks refused."""
    snapshot = {}
    for path in sorted(checkout.rglob("*")):
        relative = path.relative_to(checkout)
        if ".git" in relative.parts:
            continue
        if path.is_symlink():
            raise SystemExit(f"refusing symlink in AUR snapshot: {relative}")
        if path.is_file() and relative.as_posix() not in OWNED_FILES:
            snapshot[relative.as_posix()] = path.read_bytes()
    return snapshot


def main():
    if len(sys.argv) != 2 or not NAME.fullmatch(sys.argv[1]):
        raise SystemExit("usage: scripts/add-aur-package.py AUR-package-name")
    requested = sys.argv[1]
    query = urllib.parse.urlencode({"v": "5", "type": "info", "arg[]": requested})
    request = urllib.request.Request(
        f"https://aur.archlinux.org/rpc/?{query}", headers={"User-Agent": "personal-arch-repo/1"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.load(response)
    results = payload.get("results", []) if isinstance(payload, dict) else []
    match = next((item for item in results
                  if isinstance(item, dict) and item.get("Name") == requested), None)
    if not match:
        raise SystemExit(f"AUR package not found: {requested}")
    pkgbase = match.get("PackageBase")
    if not isinstance(pkgbase, str) or not NAME.fullmatch(pkgbase):
        raise SystemExit("AUR returned an invalid package base")
    packages_dir = ROOT / "packages"
    destination = packages_dir / pkgbase
    if destination.is_symlink() or destination.exists():
        raise SystemExit(f"package directory already exists: {destination.relative_to(ROOT)}")

    with tempfile.TemporaryDirectory(prefix="aur-recipe-") as temporary:
        checkout = Path(temporary) / "aur"
        subprocess.run(
            ["git", "clone", "--depth", "1", f"https://aur.archlinux.org/{pkgbase}.git", str(checkout)],
            check=True,
        )
        if not (checkout / "PKGBUILD").is_file() or not (checkout / ".SRCINFO").is_file():
            raise SystemExit("AUR snapshot is missing PKGBUILD or .SRCINFO")
        snapshot = _snapshot_files(checkout)

        staging = Path(tempfile.mkdtemp(dir=packages_dir,
                                         prefix=f".add-staging-{pkgbase}-"))
        try:
            for name in snapshot:
                target = staging / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(checkout / name, target)  # preserve executable bits
            # Record what upstream shipped (PKGBUILD included) so the first
            # refresh can tell "unchanged" from "changed without a pkgrel bump".
            write_lock(staging, snapshot_fingerprint(snapshot))
            unignore(staging)
            acquisition = "aur-recipe"
            recipe = (staging / "PKGBUILD").read_text(encoding="utf-8")
            descriptor = staging / "package.toml"
            descriptor.write_text(
                f'pkgbase = "{pkgbase}"\nsource = "aur"\naur_pkgbase = "{pkgbase}"\n'
                f'acquisition = "{acquisition}"\n'
                f'build_method = "{detect_build_method(recipe)}"\n'
                f'source_origin = "{detect_source_origin(acquisition)}"\n',
                encoding="utf-8",
            )
            # Check the destination path (git check-ignore works for paths
            # that do not exist yet), not the staging path.
            ignored = subprocess.run(
                ["git", "check-ignore", "-q", str(destination / "package.toml")],
                cwd=ROOT, check=False)
            if ignored.returncode == 0:
                raise SystemExit(
                    "package.toml is ignored by .gitignore and would never be committed")
            if destination.is_symlink() or destination.exists():
                raise SystemExit(
                    f"package directory already exists: {destination.relative_to(ROOT)}")
            os.rename(staging, destination)
            staging = None
        finally:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
    print(f"Imported {requested} ({pkgbase}) without executing its PKGBUILD.")
    print("The recipe was imported verbatim; the normal build gate decides whether it publishes.")


if __name__ == "__main__":
    main()
