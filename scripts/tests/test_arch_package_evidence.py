import importlib.util
import sys
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "package-intake.py"
SPEC = importlib.util.spec_from_file_location("package_intake", MODULE_PATH)
package_intake = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = package_intake
SPEC.loader.exec_module(package_intake)
summarize_arch_package = package_intake.summarize_arch_package


class ArchPackageEvidenceTests(unittest.TestCase):
    def test_extracts_runtime_metadata_and_install_paths_for_review(self):
        pkginfo = "\n".join([
            "pkgname = pacz",
            "pkgver = 0.3.1-1",
            "pkgdesc = pacman wrapper with parallel downloads",
            "url = https://github.com/TheCalmBoy/pacz",
            "arch = x86_64",
            "license = MIT",
            "depend = pacman",
            "depend = aria2-next-bin",
            "optdepend = paru: AUR updates",
            "backup = etc/pacz.conf",
        ])
        members = [
            ".BUILDINFO", ".MTREE", ".PKGINFO", "etc/", "etc/pacz.conf",
            "usr/", "usr/bin/", "usr/bin/pacz", "usr/share/licenses/pacz/LICENSE",
        ]

        result = summarize_arch_package(pkginfo, members)

        self.assertEqual(result["metadata"]["pkgname"], "pacz")
        self.assertEqual(result["metadata"]["depends"], ["pacman", "aria2-next-bin"])
        self.assertEqual(result["metadata"]["license"], ["MIT"])
        self.assertEqual(result["member_count"], 6)
        self.assertEqual(
            result["notable_paths"],
            ["etc/pacz.conf", "usr/bin/pacz", "usr/share/licenses/pacz/LICENSE"],
        )
        self.assertFalse(result["members_truncated"])

    def test_rejects_unsafe_inner_archive_paths(self):
        with self.assertRaisesRegex(ValueError, "unsafe archive member"):
            summarize_arch_package("pkgname = example\npkgver = 1-1", ["../../outside"])

    def test_rejects_incomplete_archive_inventory(self):
        with self.assertRaisesRegex(ValueError, "file list exceeded"):
            summarize_arch_package("pkgname = example\npkgver = 1-1", ["usr/bin/example"], truncated=True)


if __name__ == "__main__":
    unittest.main()
