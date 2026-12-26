import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("resolve_package", SCRIPTS / "resolve-package.py")
assert spec is not None and spec.loader is not None
resolver = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = resolver
spec.loader.exec_module(resolver)


def aur(pkgbase, method, version="1.0-1", votes=1):
    return {"pkgbase": pkgbase, "version": version, "votes": votes,
            "build_method": method, "description": ""}


def github(asset, tier, reason="no native Arch package available"):
    return {"repo": "o/r", "stars": 100, "tag": "v1", "asset_name": asset,
            "tier": tier, "asset_size": 10, "reason": reason}


class ChooseTests(unittest.TestCase):
    def test_a_vendor_archive_beats_everything(self):
        kind, pick, _ = resolver.choose(
            [aur("x-bin", "upstream_binary")], github("x.tar.gz", 2))
        self.assertEqual(kind, "github")
        self.assertEqual(pick["asset_name"], "x.tar.gz")

    def test_a_repack_beats_a_source_build_and_an_appimage(self):
        kind, pick, _ = resolver.choose(
            [aur("x", "source_build"), aur("x-desktop-bin", "upstream_binary")],
            github("X.AppImage", 5))
        self.assertEqual(kind, "aur")
        self.assertEqual(pick["pkgbase"], "x-desktop-bin")

    def test_a_repack_beats_a_deb(self):
        kind, pick, _ = resolver.choose([aur("x-desktop-bin", "upstream_binary")],
                                        github("X.deb", 3))
        self.assertEqual(kind, "aur")

    def test_a_deb_is_used_when_only_a_source_build_exists(self):
        kind, pick, _ = resolver.choose([aur("x", "source_build")], github("X.deb", 3))
        self.assertEqual(kind, "github")

    def test_a_source_build_is_the_last_resort(self):
        kind, pick, _ = resolver.choose([aur("x", "source_build")], None)
        self.assertEqual(kind, "aur")
        self.assertEqual(pick["pkgbase"], "x")

    def test_nothing_found(self):
        kind, pick, reason = resolver.choose([], None)
        self.assertIsNone(kind)
        self.assertIn("no AUR recipe", reason)

    def test_an_unknown_aur_method_is_not_treated_as_a_repack(self):
        kind, pick, _ = resolver.choose([aur("x-bin", "unknown")], github("X.deb", 3))
        self.assertEqual(kind, "github")


class NormaliseTests(unittest.TestCase):
    def test_free_text_becomes_a_slug(self):
        self.assertEqual(resolver.normalise("Pulse download manager"), "pulse-download-manager")

    def test_package_words_are_stripped(self):
        self.assertEqual(resolver.normalise("Hiddify Desktop App"), "hiddify")

    def test_blank_input_stays_blank(self):
        self.assertEqual(resolver.normalise("  "), "")


class ResolveTests(unittest.TestCase):
    def test_a_bin_suffix_is_stripped_for_the_search(self):
        seen = {}
        original_aur, original_github = resolver.aur_candidates, resolver.github_candidate
        def fake_aur(name, token=None):
            seen["aur"] = name
            return []
        def fake_github(name, token=None):
            seen["github"] = name
            return github("x.tar.gz", 2)
        resolver.aur_candidates, resolver.github_candidate = fake_aur, fake_github
        try:
            result = resolver.resolve("Squirreldisk-bin")
        finally:
            resolver.aur_candidates, resolver.github_candidate = original_aur, original_github
        self.assertEqual(seen, {"aur": "squirreldisk", "github": "squirreldisk"})
        self.assertEqual(result["source_type"], "github")


if __name__ == "__main__":
    unittest.main()
