import importlib.util
import sys
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "package-intake.py"
SPEC = importlib.util.spec_from_file_location("package_intake", MODULE_PATH)
package_intake = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = package_intake
SPEC.loader.exec_module(package_intake)
render_arch_package_recipe = package_intake.render_arch_package_recipe
render_generic_recipe = package_intake.render_generic_recipe
summarize_arch_package = package_intake.summarize_arch_package

ASSET = "pacz-0.3.1-1-x86_64.pkg.tar.zst"
SOURCE_NAME = "pacz-bin.pkg.tar.zst"
URL = (
    "https://github.com/TheCalmBoy/pacz/releases/download/v0.3.1/"
    "pacz-0.3.1-1-x86_64.pkg.tar.zst"
)
CHECKSUM = "7702aff0564dff6547cff3b82b02eecca548ea001740c07d75d318004008560b"
PKGINFO = """pkgname = pacz
pkgver = 0.3.1-1
pkgdesc = pacman wrapper with batched, mirror-aware parallel downloads via aria2-next
url = https://github.com/TheCalmBoy/pacz
arch = x86_64
license = MIT
backup = etc/pacz.conf
depend = pacman
depend = glibc
depend = gcc-libs
depend = aria2-next-bin
optdepend = paru: AUR updates during -Su/-Syu
"""
MEMBERS = [
    ".BUILDINFO",
    ".MTREE",
    ".PKGINFO",
    "etc/",
    "etc/pacz.conf",
    "usr/",
    "usr/bin/",
    "usr/bin/pacz",
]


class ArchPackageRecipeTests(unittest.TestCase):
    def recipe(self):
        evidence = summarize_arch_package(PKGINFO, MEMBERS)
        return render_arch_package_recipe(
            "pacz-bin", "0.3.1", "TheCalmBoy/pacz", SOURCE_NAME, f"{SOURCE_NAME}::{URL}", CHECKSUM, evidence
        )

    def test_repackages_payload_without_nesting_package_metadata(self):
        pkgbuild, _ = self.recipe()
        self.assertIn(f'bsdtar -xf "$srcdir/{SOURCE_NAME}" -C "$pkgdir"', pkgbuild)
        for member in ("--exclude='.PKGINFO'", "--exclude='.BUILDINFO'", "--exclude='.MTREE'"):
            self.assertIn(member, pkgbuild)
        self.assertNotIn("/opt/pacz-bin", pkgbuild)
        self.assertIn(f"noextract=('{SOURCE_NAME}')", pkgbuild)
        self.assertNotIn(ASSET, pkgbuild.split("source=")[0])
        self.assertIn("options=('!strip' '!debug')", pkgbuild)

    def test_carries_verified_upstream_metadata(self):
        pkgbuild, srcinfo = self.recipe()
        self.assertIn("depends=('pacman' 'glibc' 'gcc-libs' 'aria2-next-bin')", pkgbuild)
        self.assertIn("optdepends=('paru: AUR updates during -Su/-Syu')", pkgbuild)
        self.assertIn("backup=('etc/pacz.conf')", pkgbuild)
        self.assertIn("license=('MIT')", pkgbuild)
        self.assertIn(
            "pkgdesc='pacman wrapper with batched, mirror-aware parallel downloads via aria2-next'",
            pkgbuild,
        )
        fields = [line.strip() for line in srcinfo.splitlines()]
        self.assertIn("depends = aria2-next-bin", fields)
        self.assertIn("sha256sums = " + CHECKSUM, fields)
        self.assertIn("source = " + f"{SOURCE_NAME}::{URL}", fields)

    def test_source_name_is_version_independent(self):
        pkgbuild, srcinfo = self.recipe()
        self.assertIn(f"noextract=('{SOURCE_NAME}')", pkgbuild)
        self.assertIn(f'bsdtar -xf "$srcdir/{SOURCE_NAME}"', pkgbuild)
        self.assertIn(f"noextract = {SOURCE_NAME}", [line.strip() for line in srcinfo.splitlines()])
        self.assertIn(ASSET, pkgbuild)

    def test_declares_takeover_of_upstream_package_name(self):
        pkgbuild, srcinfo = self.recipe()
        self.assertIn("provides=('pacz')", pkgbuild)
        self.assertIn("conflicts=('pacz')", pkgbuild)
        self.assertIn("conflicts = pacz", srcinfo)

    def test_reports_excluded_metadata_members(self):
        evidence = summarize_arch_package(PKGINFO, MEMBERS)
        self.assertEqual(evidence["excluded_metadata_members"], [".BUILDINFO", ".MTREE", ".PKGINFO"])

    def test_generic_assets_keep_the_previous_layout(self):
        pkgbuild, srcinfo = render_generic_recipe(
            "tool-bin", "1.0", "owner/tool", "tool.deb", "tool.deb::https://example.invalid/tool.deb", CHECKSUM
        )
        self.assertIn('install -d "$pkgdir/opt/tool-bin"', pkgbuild)
        self.assertIn("pkgbase = tool-bin", srcinfo)


if __name__ == "__main__":
    unittest.main()
