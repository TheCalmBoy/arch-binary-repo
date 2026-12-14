import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import archive_layout as layout_module  # noqa: E402

PORTABLE = [
    "ungoogled-chromium-159/chrome",
    "ungoogled-chromium-159/chrome-wrapper",
    "ungoogled-chromium-159/chrome-sandbox",
    "ungoogled-chromium-159/chrome_crashpad_handler",
    "ungoogled-chromium-159/product_logo_48.png",
    "ungoogled-chromium-159/locales/en-US.pak",
    "ungoogled-chromium-159/resources/inspector/x.js",
]
FHS = ["pkg/usr/bin/tool", "pkg/usr/share/doc/tool/README", "pkg/etc/tool.conf"]


class ReleaseVersionTests(unittest.TestCase):
    def test_release_number_becomes_pkgrel(self):
        self.assertEqual(layout_module.release_pkgver("159.0.8154.58-2"), ("159.0.8154.58", "2"))

    def test_plain_version_keeps_pkgrel_one(self):
        self.assertEqual(layout_module.release_pkgver("v1.0.68"), ("1.0.68", "1"))

    def test_hyphenated_suffix_cannot_reach_pkgver(self):
        self.assertEqual(layout_module.release_pkgver("v3.8.55-hotfix.1"), ("3.8.55_hotfix.1", "1"))

    def test_empty_tag_is_not_fatal(self):
        self.assertEqual(layout_module.release_pkgver(""), ("0", "1"))


class ClassifyTests(unittest.TestCase):
    def test_portable_bundle_is_recognised(self):
        result = layout_module.classify_layout(PORTABLE)
        self.assertTrue(result["single_root"])
        self.assertTrue(result["portable"])
        self.assertFalse(result["fhs_layout"])
        self.assertEqual(result["root_prefix"], "ungoogled-chromium-159/")
        self.assertTrue(result["has_sandbox"])

    def test_fhs_archive_is_recognised(self):
        result = layout_module.classify_layout(FHS)
        self.assertTrue(result["single_root"])
        self.assertFalse(result["portable"])
        self.assertTrue(result["fhs_layout"])

    def test_loose_archive_is_not_treated_as_fhs(self):
        result = layout_module.classify_layout(["tool", "README.md", "docs/manual.txt"])
        self.assertFalse(result["single_root"])
        self.assertFalse(result["fhs_layout"])
        self.assertTrue(result["portable"])

    def test_unsafe_member_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unsafe archive member path"):
            layout_module.classify_layout(["ok/file", "../escape"])

    def test_empty_listing_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "empty"):
            layout_module.classify_layout(["", "."])


class LauncherTests(unittest.TestCase):
    def test_vendor_wrapper_is_preferred(self):
        chosen = layout_module.choose_launcher(layout_module.classify_layout(PORTABLE), "ungoogled-chromium-bin")
        assert chosen is not None
        self.assertEqual(chosen["entry"], "chrome-wrapper")
        self.assertEqual(chosen["name"], "ungoogled-chromium")
        self.assertEqual(chosen["target"], "/opt/ungoogled-chromium-bin/chrome-wrapper")

    def test_helper_binaries_are_never_the_launcher(self):
        layout = layout_module.classify_layout(
            ["app/chrome-sandbox", "app/chrome_crashpad_handler", "app/realapp"])
        chosen = layout_module.choose_launcher(layout, "realapp-bin")
        assert chosen is not None
        self.assertEqual(chosen["entry"], "realapp")

    def test_no_executable_means_no_launcher(self):
        layout = layout_module.classify_layout(["app/readme.md", "app/data/file.dat"])
        self.assertIsNone(layout_module.choose_launcher(layout, "thing-bin"))


class DependencyTests(unittest.TestCase):
    def test_known_sonames_map_to_packages(self):
        dependencies, unmapped = layout_module.dependencies_from_elf(
            ["libgtk-3.so.0", "libnss3.so", "libc.so.6", "libvulkan.so.1"])
        self.assertEqual(dependencies, ["glibc", "gtk3", "nss", "vulkan-icd-loader"])
        self.assertEqual(unmapped, [])

    def test_unknown_sonames_are_reported_not_guessed(self):
        dependencies, unmapped = layout_module.dependencies_from_elf(["libmystery.so.1"])
        self.assertEqual(dependencies, [])
        self.assertEqual(unmapped, ["libmystery.so.1"])


class RenderTests(unittest.TestCase):
    def render(self, members, needed=None, pkgbase="ungoogled-chromium-bin"):
        layout = layout_module.classify_layout(members)
        return layout_module.render_archive_recipe(
            pkgbase, "159.0", "o/r", "app.tar.xz",
            "app.tar.xz::https://example.invalid/app.tar.xz", "b" * 64,
            layout, {"needed": needed or []})

    def test_portable_recipe_installs_under_opt_and_links_a_command(self):
        pkgbuild, srcinfo = self.render(PORTABLE, ["libgtk-3.so.0"])
        self.assertIn('install -d "$pkgdir/opt/ungoogled-chromium-bin"', pkgbuild)
        self.assertIn("--strip-components=1", pkgbuild)
        self.assertIn("ln -sf '/opt/ungoogled-chromium-bin/chrome-wrapper' "
                      '"$pkgdir/usr/bin/ungoogled-chromium"', pkgbuild)
        self.assertIn("depends=('gtk3')", pkgbuild)
        self.assertIn("options=('!strip' '!debug')", pkgbuild)
        self.assertIn("noextract=('app.tar.xz')", pkgbuild)
        self.assertIn("\tdepends = gtk3", srcinfo)

    def test_generated_desktop_entry_points_at_the_command(self):
        pkgbuild, _ = self.render(PORTABLE)
        self.assertIn("Exec=/usr/bin/ungoogled-chromium %U", pkgbuild)
        self.assertIn("Icon=ungoogled-chromium", pkgbuild)

    def test_fhs_archive_is_extracted_straight_into_the_package(self):
        pkgbuild, _ = self.render(FHS, pkgbase="tool-bin")
        self.assertIn('-C "$pkgdir" --strip-components=1', pkgbuild)
        self.assertNotIn("/opt/tool-bin", pkgbuild)
        self.assertNotIn("ln -sf", pkgbuild)

    def test_unsafe_sonames_do_not_become_dependencies(self):
        pkgbuild, _ = self.render(PORTABLE, ["libmystery.so.1"])
        self.assertNotIn("libmystery", pkgbuild)


if __name__ == "__main__":
    unittest.main()
