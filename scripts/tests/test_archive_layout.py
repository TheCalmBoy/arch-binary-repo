import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import archive_layout as layout_module  # noqa: E402

# package-intake.py has no owned test file in this fix squad; its recipe /
# token / checksum regressions live here alongside the archive renderer.
_spec = importlib.util.spec_from_file_location("package_intake", SCRIPTS / "package-intake.py")
package_intake = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = package_intake
_spec.loader.exec_module(package_intake)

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
                      '"$pkgdir"/\'usr/bin/ungoogled-chromium\'', pkgbuild)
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

    def test_fhs_at_root_keeps_usr(self):
        # usr/bin + etc at the top: stripping one component would install
        # bin/tool at the package root.
        members = ["usr/bin/tool", "etc/tool.conf"]
        layout = layout_module.classify_layout(members)
        self.assertTrue(layout["fhs_layout"])
        self.assertEqual(layout["strip_components"], 0)
        pkgbuild, _ = self.render(members, pkgbase="tool-bin")
        self.assertIn('-C "$pkgdir"\n', pkgbuild)
        self.assertNotIn("--strip-components", pkgbuild)

    def test_usr_only_archive_is_fhs_without_stripping(self):
        layout = layout_module.classify_layout(["usr/bin/tool", "usr/share/doc/tool/README"])
        self.assertTrue(layout["fhs_layout"])
        self.assertEqual(layout["strip_components"], 0)
        pkgbuild, _ = self.render(["usr/bin/tool"], pkgbase="tool-bin")
        self.assertNotIn("--strip-components", pkgbuild)

    def test_wrapper_fhs_strips_only_the_wrapper(self):
        layout = layout_module.classify_layout(FHS)
        self.assertEqual(layout["strip_components"], 1)

    def test_fhs_with_readme_beside_usr_is_still_fhs(self):
        layout = layout_module.classify_layout(
            ["usr/bin/tool", "README.md", "etc/tool.conf"])
        self.assertTrue(layout["fhs_layout"])
        self.assertEqual(layout["strip_components"], 0)

    def test_shell_metacharacters_in_member_names_are_rejected(self):
        for member in ("app/$(touch${IFS}/tmp/pwn)-icon.png",
                       "app/`id`-icon.png",
                       'app/a"b-icon.png',
                       "app/a'b-icon.png",
                       "app/a\nb-icon.png"):
            with self.subTest(member=member):
                with self.assertRaisesRegex(ValueError, "unsafe archive member"):
                    layout_module.classify_layout(["app/tool", member])

    def test_hand_built_layout_icon_and_desktop_paths_are_quoted(self):
        # Defense in depth: even bypassing classify_layout, an archive-derived
        # icon/desktop path must not reach package() inside double quotes.
        layout = {
            "fhs_layout": False, "single_root": True, "root_prefix": "app/",
            "strip_components": 1,
            "executables": ["tool"], "wrappers": [],
            "icons": ["$(touch${IFS}/tmp/pwn)-icon.png"],
            "desktop_entries": ["x.desktop"],
        }
        pkgbuild, _ = layout_module.render_archive_recipe(
            "tool-bin", "1.0", "o/r", "app.tar.xz",
            "app.tar.xz::https://example.invalid/app.tar.xz", "b" * 64, layout, {})
        self.assertNotIn('"$pkgdir/opt/tool-bin/$(', pkgbuild)
        self.assertIn('"$pkgdir"/\'opt/tool-bin/$(touch${IFS}/tmp/pwn)-icon.png\'', pkgbuild)

    def test_invalid_recipe_fields_fail_closed(self):
        layout = layout_module.classify_layout(PORTABLE)
        base = dict(pkgbase="tool-bin", version="1.0", repo="o/r",
                    source_name="app.tar.xz",
                    source="app.tar.xz::https://example.invalid/app.tar.xz",
                    checksum="b" * 64)
        for override in ({"pkgbase": "tool$(id)-bin"}, {"version": "1.0\npkgrel=9"},
                         {"repo": "o/r;id"}, {"source_name": "../app.tar.xz"},
                         {"source_name": "a'b.tar.xz"},
                         {"source": "x::https://e.invalid/a b"},
                         {"source": "x::https://e.invalid/a\nsource=('evil')"},
                         {"checksum": "not-a-hash"}):
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    layout_module.render_archive_recipe(
                        **{**base, **override}, layout=layout, elf_evidence={})
        with self.assertRaises(ValueError):
            layout_module.render_archive_recipe(
                **base, layout=layout, elf_evidence={}, pkgrel="1;id")

    def test_tilde_and_at_source_names_render(self):
        # Debian-style ~rc and @version asset names are legit upstream
        # filenames and shell-safe in the renderer's quoted positions.
        layout = layout_module.classify_layout(PORTABLE)
        for source_name in ("foo_1.0~rc1_amd64.tar.xz", "foo@1.0-linux.tar.xz"):
            with self.subTest(source_name=source_name):
                pkgbuild, srcinfo = layout_module.render_archive_recipe(
                    "tool-bin", "1.0", "o/r", source_name,
                    f"{source_name}::https://example.invalid/{source_name}",
                    "b" * 64, layout, {"needed": []})
                self.assertIn(f"noextract=('{source_name}')", pkgbuild)
                self.assertIn(f"\tnoextract = {source_name}", srcinfo)
        for source_name in ("~foo.tar.xz", "foo bar.tar.xz", "foo;id.tar.xz",
                            "../foo.tar.xz"):
            with self.subTest(source_name=source_name):
                with self.assertRaises(ValueError):
                    layout_module.render_archive_recipe(
                        "tool-bin", "1.0", "o/r", source_name,
                        "x::https://example.invalid/x", "b" * 64, layout, {})

    def test_single_file_archive_has_no_payload(self):
        with self.assertRaisesRegex(ValueError, "no payload"):
            layout_module.classify_layout(["tool"])


class LauncherHardeningTests(unittest.TestCase):
    def test_exact_name_beats_wrapper_hint(self):
        layout = layout_module.classify_layout(
            ["app/run-tests", "app/myapp", "app/runtime-helper"])
        chosen = layout_module.choose_launcher(layout, "myapp-bin")
        assert chosen is not None
        self.assertEqual(chosen["entry"], "myapp")

    def test_license_is_never_the_launcher(self):
        layout = layout_module.classify_layout(["app/LICENSE", "app/realbin"])
        chosen = layout_module.choose_launcher(layout, "other-bin")
        assert chosen is not None
        self.assertEqual(chosen["entry"], "realbin")

    def test_wrapper_branch_also_filters_unsafe(self):
        layout = {"executables": ["chrome-sandbox"], "wrappers": ["chrome-sandbox"]}
        self.assertIsNone(layout_module.choose_launcher(layout, "thing-bin"))


class IntakeHardeningTests(unittest.TestCase):
    CHECKSUM = "a" * 64

    def arch_evidence(self, pkginfo, members=("usr/bin/foo", "etc/foo.conf")):
        return package_intake.summarize_arch_package(pkginfo, list(members))

    def render_arch(self, evidence, launcher=None):
        return package_intake.render_arch_package_recipe(
            "foo-bin", "1.0", "o/foo", "foo-bin.pkg.tar.zst",
            "foo-bin.pkg.tar.zst::https://example.invalid/foo.pkg.tar.zst",
            self.CHECKSUM, evidence, launcher=launcher)

    def test_pkginfo_replaces_conflicts_provides_core_names_rejected(self):
        evidence = self.arch_evidence(
            "pkgname = foo\npkgver = 1.0-1\narch = x86_64\n"
            "replaces = pacman\nconflict = linux\nprovides = systemd\n"
            "provides = foo\ndepend = pacman\nbackup = etc/shadow\n"
            "backup = etc/foo.conf\n")
        pkgbuild, srcinfo = self.render_arch(evidence)
        self.assertNotIn("replaces", pkgbuild)
        self.assertNotIn("conflicts=('linux')", pkgbuild)
        self.assertNotIn("provides=('systemd')", pkgbuild)
        self.assertIn("provides=('foo')", pkgbuild)
        self.assertIn("conflicts=('foo')", pkgbuild)
        # Depending on a core package is legitimate; replacing it is not.
        self.assertIn("depends=('pacman')", pkgbuild)
        self.assertIn("backup=('etc/foo.conf')", pkgbuild)
        self.assertNotIn("etc/shadow", pkgbuild + srcinfo)
        self.assertTrue(evidence["relation_issues"])
        reasons = package_intake.llm_fallback_reasons(
            {"arch_package_evidence": evidence})
        self.assertTrue(any("relations" in reason for reason in reasons), reasons)

    def test_hand_built_evidence_relations_still_validated_at_render(self):
        evidence = {"metadata": {"pkgname": "foo", "pkgver": "1.0-1",
                                 "replaces": ["pacman"],
                                 "conflict": ["pacman"],
                                 "provides": ["glibc"],
                                 "backup": ["etc/shadow"]},
                    "notable_paths": []}
        pkgbuild, _ = self.render_arch(evidence)
        self.assertNotIn("replaces", pkgbuild)
        self.assertNotIn("pacman", pkgbuild)
        self.assertNotIn("glibc", pkgbuild)
        self.assertNotIn("etc/shadow", pkgbuild)

    def test_foreign_arch_pkginfo_rejected(self):
        with self.assertRaisesRegex(ValueError, "aarch64"):
            self.arch_evidence("pkgname = foo\npkgver = 1.0-1\narch = aarch64\n")

    def test_launcher_name_injection_falls_back_and_is_quoted(self):
        elf = {"binaries": [{"path": 'opt/foo/a"$(id>/tmp/pwn)"b'}]}
        launcher = package_intake.launcher_for(None, None, elf, "foo-bin")
        assert launcher is not None
        self.assertEqual(launcher["name"], "foo")
        evidence = self.arch_evidence("pkgname = foo\npkgver = 1.0-1\narch = x86_64\n")
        pkgbuild, _ = self.render_arch(evidence, launcher=launcher)
        self.assertNotIn('"$pkgdir/usr/bin/a"', pkgbuild)
        self.assertIn('"$pkgdir"/\'usr/bin/foo\'', pkgbuild)
        # Even a hand-built hostile launcher is quoted, never interpolated
        # inside double quotes.
        hostile = {"name": 'a"$(id)"b', "target": "/opt/foo/x"}
        pkgbuild, _ = self.render_arch(evidence, launcher=hostile)
        self.assertNotIn('"$pkgdir/usr/bin/a"$(id)"b"', pkgbuild)
        self.assertIn('\'usr/bin/a"$(id)"b\'', pkgbuild)

    def test_generic_recipe_source_url_quoted_and_validated(self):
        pkgbuild, _ = package_intake.render_generic_recipe(
            "tool-bin", "1.0", "o/tool", "tool.deb",
            "tool.deb::https://example.invalid/a'b.deb", self.CHECKSUM)
        self.assertIn("source=('tool.deb::https://example.invalid/a'\\''b.deb')", pkgbuild)
        for source in ("x::https://e.invalid/a b",
                       "x::https://e.invalid/a\nsource=('evil')"):
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    package_intake.render_generic_recipe(
                        "tool-bin", "1.0", "o/tool", "tool.deb", source, self.CHECKSUM)
        with self.assertRaises(ValueError):
            package_intake.render_generic_recipe(
                "tool$(id)-bin", "1.0", "o/tool", "tool.deb",
                "tool.deb::https://example.invalid/tool.deb", self.CHECKSUM)

    def test_github_token_only_to_exact_api_host(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "fake-token"}):
            self.assertIn("Authorization", package_intake.github_headers(
                url="https://api.github.com/repos/o/r"))
            for url in ("https://api.github.com.evil.example/repos/o/r",
                        "https://evil.example/?api.github.com",
                        "https://evil.example/api.github.com",
                        "http://api.github.com/repos/o/r",
                        "https://raw.githubusercontent.com/o/r/README.md",
                        None):
                with self.subTest(url=url):
                    self.assertNotIn("Authorization",
                                     package_intake.github_headers(url=url))

    def test_checksum_manifest_mismatch_is_failure_not_verified(self):
        good = "a" * 64
        bad = "b" * 64
        self.assertEqual(package_intake.checksum_manifest_status(
            f"{good}  foo.tar.gz\n", "foo.tar.gz", good), "matched")
        self.assertEqual(package_intake.checksum_manifest_status(
            f"{bad}  foo.tar.gz\n", "foo.tar.gz", good), "mismatch")
        self.assertEqual(package_intake.checksum_manifest_status(
            f"{good}  other.tar.gz\n", "foo.tar.gz", good), "absent")
        # Router wording: recorded unless a manifest actually matched.
        evidence = {"asset_sha256": good, "asset_url": "https://e.invalid/x",
                    "artifact_ranking": {"note": "ambiguous"}}
        payload, _ = package_intake.build_router_payload(
            "foo-bin", "1", "1", "1", evidence, [], {})
        text = " ".join(payload["evidence_bundle"]["validation_output"])
        self.assertIn("recorded", text)
        self.assertNotIn("verified", text)


if __name__ == "__main__":
    unittest.main()
