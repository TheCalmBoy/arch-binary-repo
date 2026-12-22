"""Read and validate the package catalog.

The catalog is the signing allowlist: .SRCINFO identity (pkgbase,
pkgnames, version, arch, declared relations) is parsed and validated by
catalog_allowlist.py here, at matrix time, so a malformed catalog fails
deterministically before anything is built or signed.  No human review
is involved; the machine gate plus the evidence bundle is the control.
"""

import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from catalog_allowlist import parse_srcinfo, spec_for  # noqa: E402
from package_metadata import enforce_naming, resolve_provenance  # noqa: E402
PACKAGES = ROOT / "packages"
NAME = re.compile(r"^[A-Za-z0-9@._+-]+$")


def catalog():
    result = []
    package_names = set()
    for folder in sorted(PACKAGES.iterdir()):
        if folder.is_symlink():
            raise ValueError(f"package directory symlinks are not allowed: {folder.name}")
        if not folder.is_dir():
            continue
        descriptor = folder / "package.toml"
        recipe = folder / "PKGBUILD"
        srcinfo = folder / ".SRCINFO"
        if not descriptor.is_file() or not recipe.is_file() or not srcinfo.is_file():
            raise ValueError(f"{folder.name}: package.toml, PKGBUILD, and .SRCINFO are required")
        if any(path.is_symlink() for path in folder.rglob("*")):
            raise ValueError(f"{folder.name}: symlinks are not allowed in package recipes")
        data = tomllib.loads(descriptor.read_text(encoding="utf-8"))
        pkgbase = data.get("pkgbase")
        source = data.get("source")
        if (folder.name != pkgbase or not isinstance(pkgbase, str) or not NAME.fullmatch(pkgbase)):
            raise ValueError(f"{folder.name}: directory and pkgbase must match and end in -bin")
        if source not in {"aur", "custom"}:
            raise ValueError(f"{pkgbase}: source must be 'aur' or 'custom'")
        if source == "aur" and data.get("aur_pkgbase") != pkgbase:
            raise ValueError(f"{pkgbase}: aur_pkgbase must match pkgbase")
        default_acquisition = "aur-recipe" if source == "aur" else "custom"
        acquisition = data.get("acquisition", default_acquisition)
        if acquisition not in {"upstream-binary", "aur-recipe", "aur-binary", "aur-source", "github-source", "custom"}:
            raise ValueError(f"{pkgbase}: unsupported acquisition method {acquisition!r}")
        parsed = parse_srcinfo(srcinfo.read_text(encoding="utf-8"),
                               source=f"packages/{pkgbase}/.SRCINFO")
        if parsed["pkgbase"] != pkgbase:
            raise ValueError(f"{pkgbase}: .SRCINFO pkgbase does not match package.toml")
        for name in parsed["packages"]:
            if name in package_names:
                raise ValueError(f"{pkgbase}: pkgname must be unique across the catalog: {name!r}")
            package_names.add(name)
            spec = spec_for(parsed, name)
            if not {"x86_64", "any"}.intersection(spec["arch"]):
                raise ValueError(
                    f"{name}: arch {spec['arch']} contains neither x86_64 nor "
                    "any; this repository cannot publish it")
        build_method, source_origin = resolve_provenance(data, recipe.read_text(encoding="utf-8"))
        enforce_naming(build_method, pkgbase)
        result.append({"pkgbase": pkgbase, "source": source,
                       "build_method": build_method, "source_origin": source_origin})
    return result


def main():
    try:
        entries = catalog()
        if len(sys.argv) > 1 and sys.argv[1] == "matrix":
            print(json.dumps({"include": entries}, separators=(",", ":")))
            return
        print(json.dumps(entries, indent=2))
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        print(f"catalog error: {error}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
