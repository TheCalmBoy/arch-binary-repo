import importlib.util
import sys
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "package-intake.py"
SPEC = importlib.util.spec_from_file_location("package_intake_gaps", MODULE_PATH)
intake = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = intake
SPEC.loader.exec_module(intake)

CHECKSUM = "a" * 64


class TemplateTrackingPatternsTest(unittest.TestCase):
    def test_tag_in_path_and_version_in_filename_both_templated(self):
        asset, source = intake.template_tracking_patterns(
            "clash-party-linux-2.0.6-x64.pkg.tar.zst",
            "https://github.com/o/r/releases/download/v2.0.6/clash-party-linux-2.0.6-x64.pkg.tar.zst",
            "v2.0.6", "2.0.6")
        self.assertEqual(asset, "clash-party-linux-{pkgver}-x64.pkg.tar.zst")
        self.assertEqual(
            source,
            "https://github.com/o/r/releases/download/{tag}/clash-party-linux-{pkgver}-x64.pkg.tar.zst")

    def test_no_version_anywhere_returns_none(self):
        self.assertEqual(
            intake.template_tracking_patterns("app.tar.gz", "https://x/app.tar.gz", "v1.0", "1.0"),
            (None, None))


class SkipAurReferenceTest(unittest.TestCase):
    def test_flag_values(self):
        for value in ("1", "true", "YES"):
            self.assertTrue(intake.skip_aur_reference({"INTAKE_SKIP_AUR_REFERENCE": value}))
        for value in ("", "0", "false"):
            self.assertFalse(intake.skip_aur_reference({"INTAKE_SKIP_AUR_REFERENCE": value}))


class GenericFallbackTest(unittest.TestCase):
    def test_repo_description_and_license_used(self):
        pkgbuild, srcinfo = intake.render_generic_recipe(
            "foo-bin", "1.0", "o/foo", "foo.tar.gz",
            "foo.tar.gz::https://github.com/o/foo/releases/download/v1.0/foo.tar.gz",
            CHECKSUM, fallback_description="A foo tool", fallback_license="MIT")
        self.assertIn("pkgdesc='A foo tool'", pkgbuild)
        self.assertIn("license=('MIT')", pkgbuild)
        self.assertIn("pkgdesc = A foo tool", srcinfo)
        self.assertIn("license = MIT", srcinfo)

    def test_defaults_without_fallback(self):
        pkgbuild, _ = intake.render_generic_recipe(
            "foo-bin", "1.0", "o/foo", "foo.tar.gz",
            "foo.tar.gz::https://github.com/o/foo/releases/download/v1.0/foo.tar.gz",
            CHECKSUM)
        self.assertIn("Candidate package for foo-bin", pkgbuild)
        self.assertIn("license=('custom')", pkgbuild)


if __name__ == "__main__":
    unittest.main()
