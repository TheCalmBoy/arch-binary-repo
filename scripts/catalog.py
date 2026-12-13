#!/usr/bin/env python3
"""Read and validate the reviewed package catalog."""

import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from package_metadata import resolve_provenance  # noqa: E402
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
        if (folder.name != pkgbase or not isinstance(pkgbase, str) or not NAME.fullmatch(pkgbase)
                or not pkgbase.endswith("-bin")):
            raise ValueError(f"{folder.name}: directory and pkgbase must match and end in -bin")
        if source not in {"aur", "custom"}:
            raise ValueError(f"{pkgbase}: source must be 'aur' or 'custom'")
        if source == "aur" and data.get("aur_pkgbase") != pkgbase:
            raise ValueError(f"{pkgbase}: aur_pkgbase must match pkgbase")
        default_acquisition = "aur-recipe" if source == "aur" else "custom"
        acquisition = data.get("acquisition", default_acquisition)
        if acquisition not in {"upstream-binary", "aur-recipe", "aur-binary", "aur-source", "github-source", "custom"}:
            raise ValueError(f"{pkgbase}: unsupported acquisition method {acquisition!r}")
        srcinfo_lines = srcinfo.read_text(encoding="utf-8").splitlines()
        src_pkgbase = next((line.partition("=")[2].strip() for line in srcinfo_lines if line.partition("=")[0].strip() == "pkgbase"), None)
        if src_pkgbase != pkgbase:
            raise ValueError(f"{pkgbase}: .SRCINFO pkgbase does not match package.toml")
        for line in srcinfo_lines:
            key, separator, value = line.partition("=")
            if separator and key.strip() == "pkgname":
                name = value.strip()
                if not NAME.fullmatch(name) or not name.endswith("-bin") or name in package_names:
                    raise ValueError(f"{pkgbase}: package name must be unique and end in -bin: {name!r}")
                package_names.add(name)
        if not any(line.partition("=")[0].strip() == "pkgname" for line in srcinfo_lines):
            raise ValueError(f"{pkgbase}: .SRCINFO declares no pkgname")
        build_method, source_origin = resolve_provenance(data, recipe.read_text(encoding="utf-8"))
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
