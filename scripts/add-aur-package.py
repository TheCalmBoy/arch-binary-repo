"""Import an AUR recipe without executing it."""

import json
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
NAME = re.compile(r"^[A-Za-z0-9@._+-]+$")


def main():
    if len(sys.argv) != 2 or not NAME.fullmatch(sys.argv[1]):
        raise SystemExit("usage: scripts/add-aur-package.py AUR-package-name")
    requested = sys.argv[1]
    if not requested:
        raise SystemExit("only AUR package bases ending in -bin are accepted")
    query = urllib.parse.urlencode({"v": "5", "type": "info", "arg[]": requested})
    request = urllib.request.Request(
        f"https://aur.archlinux.org/rpc/?{query}", headers={"User-Agent": "personal-arch-repo/1"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        results = json.load(response).get("results", [])
    match = next((item for item in results if item["Name"] == requested), None)
    if not match:
        raise SystemExit(f"AUR package not found: {requested}")
    pkgbase = match["PackageBase"]
    if not NAME.fullmatch(pkgbase):
        raise SystemExit("AUR returned an invalid package base")
    destination = ROOT / "packages" / pkgbase
    if destination.exists():
        raise SystemExit(f"package directory already exists: {destination.relative_to(ROOT)}")

    with tempfile.TemporaryDirectory(prefix="aur-recipe-") as temporary:
        checkout = Path(temporary) / "aur"
        subprocess.run(
            ["git", "clone", "--depth", "1", f"https://aur.archlinux.org/{pkgbase}.git", str(checkout)],
            check=True,
        )
        if any(item.is_symlink() for item in checkout.rglob("*")):
            raise SystemExit("refusing symlink in AUR snapshot")
        if not (checkout / "PKGBUILD").is_file() or not (checkout / ".SRCINFO").is_file():
            raise SystemExit("AUR snapshot is missing PKGBUILD or .SRCINFO")
        destination.mkdir(parents=True)
        snapshot = {}
        for item in checkout.iterdir():
            if item.name == ".git" or item.name in OWNED_FILES:
                continue
            if item.is_symlink():
                raise SystemExit(f"refusing symlink in AUR snapshot: {item.name}")
            target = destination / item.name
            shutil.copytree(item, target) if item.is_dir() else shutil.copy2(item, target)
            for path in sorted(target.rglob("*")) if target.is_dir() else [target]:
                if path.is_file():
                    snapshot[path.relative_to(destination).as_posix()] = path.read_bytes()
    # Record what upstream shipped (PKGBUILD included) so the first refresh
    # can tell "unchanged" from "changed without a pkgrel bump".
    write_lock(destination, snapshot_fingerprint(snapshot))
    unignore(destination)
    descriptor = destination / "package.toml"
    acquisition = "aur-recipe"
    recipe = (destination / "PKGBUILD").read_text(encoding="utf-8")
    build_method = detect_build_method(recipe)
    source_origin = detect_source_origin(acquisition)
    descriptor.write_text(
        f'pkgbase = "{pkgbase}"\nsource = "aur"\naur_pkgbase = "{pkgbase}"\nacquisition = "{acquisition}"\n'
        f'build_method = "{build_method}"\nsource_origin = "{source_origin}"\n', encoding="utf-8"
    )
    if not descriptor.is_file():
        raise SystemExit("package.toml was not written")
    ignored = subprocess.run(["git", "check-ignore", "-q", str(descriptor)], cwd=ROOT, check=False)
    if ignored.returncode == 0:
        raise SystemExit("package.toml is ignored by .gitignore and would never be committed")
    print(f"Imported {requested} ({pkgbase}) without executing its PKGBUILD.")
    print("The recipe was imported verbatim; the normal build gate decides whether it publishes.")


if __name__ == "__main__":
    main()
