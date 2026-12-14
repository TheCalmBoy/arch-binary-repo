import importlib.util
import sys
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "package-intake.py"
SPEC = importlib.util.spec_from_file_location("package_intake", MODULE_PATH)
package_intake = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = package_intake
SPEC.loader.exec_module(package_intake)
render_deb_recipe = package_intake.render_deb_recipe
summarize_deb_package = package_intake.summarize_deb_package

CHECKSUM = "a23df60f19f11074b6c76d4f0e2f48af3937191e4bc87cd313d86a62c3d165f1"
SOURCE_NAME = "pulse-download-manager-bin.deb"
URL = (
    "https://github.com/TheGreatAzizi/Pulse-Download-Manager/releases/download/"
    "v1.0.68/Pulse-1.0.68-amd64.deb"
)
CONTROL = """Package: pulse-download-manager
Version: 1.0.68
License: GPL-3.0-or-later
Architecture: amd64
Homepage: https://github.com/TheGreatAzizi/Pulse-Download-Manager
Depends: libgtk-3-0, libnotify4 (>= 0.7), libnss3, libxss1, libxtst6, xdg-utils, libatspi2.0-0, libuuid1, libsecret-1-0, libcups2 | libcups
Recommends: libappindicator3-1
Description:
  Pulse is a cross-platform download manager for direct links, YouTube videos, torrents and FTP transfers.
"""
MEMBERS = [
    "./",
    "./opt/",
    "./opt/Pulse/",
    "./opt/Pulse/pulse-download-manager",
    "./opt/Pulse/chrome-sandbox",
    "./opt/Pulse/resources/app.asar",
    "./usr/",
    "./usr/share/applications/pulse-download-manager.desktop",
    "./usr/share/icons/hicolor/1024x1024/apps/pulse-download-manager.png",
]


class DebPackageRecipeTests(unittest.TestCase):
    def evidence(self):
        return summarize_deb_package(CONTROL, "data.tar.xz", MEMBERS)

    def recipe(self):
        return render_deb_recipe(
            "pulse-download-manager-bin",
            "1.0.68",
            "TheGreatAzizi/Pulse-Download-Manager",
            SOURCE_NAME,
            f"{SOURCE_NAME}::{URL}",
            CHECKSUM,
            self.evidence(),
        )

    def test_maps_debian_dependencies_to_arch_package_names(self):
        evidence = self.evidence()
        self.assertEqual(
            evidence["depends"],
            ["gtk3", "libnotify", "nss", "libxss", "libxtst", "xdg-utils", "at-spi2-core", "util-linux", "libsecret"],
        )
        self.assertEqual(evidence["recommends"], ["libappindicator-gtk3"])
        self.assertEqual(evidence["unmapped_debian_dependencies"], ["libcups2"])

    def test_reports_alternatives_instead_of_guessing(self):
        evidence = self.evidence()
        self.assertNotIn("cups", evidence["depends"])
        self.assertIn("libcups2", evidence["unmapped_debian_dependencies"])

    def test_detects_electron_payload(self):
        evidence = self.evidence()
        self.assertTrue(evidence["electron_bundle"])
        self.assertTrue(evidence["bundled_chrome_sandbox"])
        self.assertIn("usr/share/applications/pulse-download-manager.desktop", evidence["notable_paths"])

    def test_extracts_only_the_data_payload(self):
        pkgbuild, srcinfo = self.recipe()
        self.assertIn('ar t "$srcdir/' + SOURCE_NAME + '"', pkgbuild)
        self.assertIn("bsdtar -xpf - -C \"$pkgdir\"", pkgbuild)
        self.assertIn(f"noextract=('{SOURCE_NAME}')", pkgbuild)
        self.assertNotIn("control.tar", pkgbuild)
        self.assertNotIn("debian-binary", pkgbuild)
        self.assertIn(f"sha256sums = {CHECKSUM}", srcinfo)

    def test_electron_payload_keeps_binaries_intact(self):
        pkgbuild, srcinfo = self.recipe()
        self.assertIn("options=('!strip' '!debug')", pkgbuild)
        self.assertIn("options = !strip", srcinfo)
        self.assertIn("options = !debug", srcinfo)

    def test_plain_payload_keeps_normal_stripping(self):
        plain = summarize_deb_package(CONTROL, "data.tar.xz", [
            "./opt/tool/", "./opt/tool/tool",
            "./usr/share/applications/tool.desktop",
            "./usr/share/icons/hicolor/256x256/apps/tool.png",
        ])
        pkgbuild, _ = render_deb_recipe(
            "tool-bin", "1.0", "owner/tool", "tool-bin.deb",
            "tool-bin.deb::https://example.invalid/tool.deb", CHECKSUM, plain,
        )
        self.assertIn("options=('!strip' '!debug')", pkgbuild)

    def test_carries_evidence_backed_metadata(self):
        pkgbuild, srcinfo = self.recipe()
        self.assertIn("license=('GPL-3.0-or-later')", pkgbuild)
        self.assertIn("url='https://github.com/TheGreatAzizi/Pulse-Download-Manager'", pkgbuild)
        self.assertIn(
            "pkgdesc='Pulse is a cross-platform download manager for direct links, YouTube videos, "
            "torrents and FTP transfers.'",
            pkgbuild,
        )
        self.assertIn("optdepends=('libappindicator-gtk3: recommended by upstream')", pkgbuild)
        self.assertIn("pkgbase = pulse-download-manager-bin", srcinfo)

    def test_rejects_incomplete_control_metadata(self):
        with self.assertRaisesRegex(ValueError, "lacks Package or Version"):
            summarize_deb_package("Package: only-name\n", "data.tar.xz", MEMBERS)

    def test_rejects_unsafe_payload_paths(self):
        with self.assertRaisesRegex(ValueError, "unsafe archive member"):
            summarize_deb_package(CONTROL, "data.tar.xz", ["../../etc/shadow"])


if __name__ == "__main__":
    unittest.main()
