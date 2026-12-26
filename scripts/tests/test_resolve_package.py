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
            [aur("x", "source_build"), aur("x-bin", "upstream_binary")],
            github("X.AppImage", 5), name="x")
        self.assertEqual(kind, "aur")
        self.assertEqual(pick["pkgbase"], "x-bin")

    def test_a_repack_beats_a_deb(self):
        kind, pick, _ = resolver.choose([aur("x-bin", "upstream_binary")],
                                        github("X.deb", 3), name="x")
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


class ExactNameTests(unittest.TestCase):
    def test_exact_aur_source_beats_substring_bin(self):
        kind, pick, _ = resolver.choose(
            [aur("git", "source_build"), aur("git-lfs-bin", "upstream_binary")],
            None, name="git")
        self.assertEqual(kind, "aur")
        self.assertEqual(pick["pkgbase"], "git")

    def test_substring_bin_alone_is_never_the_pick(self):
        kind, pick, reason = resolver.choose(
            [aur("foo-tools-bin", "upstream_binary")], None, name="foo")
        self.assertIsNone(kind)
        self.assertIsNone(pick)
        self.assertIn("substring", reason)

    def test_exact_unknown_aur_is_reported_not_erased(self):
        kind, pick, reason = resolver.choose(
            [aur("foo", "unknown")], None, name="foo")
        self.assertIsNone(kind)
        self.assertIn("could not be verified", reason)

    def test_exact_github_repo_failure_does_not_fall_back_to_lookalike(self):
        import json as json_module
        calls = []

        def fake_get(url, accept="application/vnd.github+json", token=None):
            calls.append(url)
            if "search/repositories" in url:
                return json_module.dumps({"items": [
                    {"full_name": "real/foo", "stargazers_count": 9999},
                    {"full_name": "evil/foo-fork", "stargazers_count": 1},
                ]}).encode()
            if "/repos/real/foo/" in url:
                raise resolver.urllib.error.URLError("404")
            return json_module.dumps({
                "tag_name": "v1",
                "assets": [{"name": "foo-linux-x86_64.tar.gz", "size": 100,
                            "browser_download_url": "https://example.test/foo.tar.gz"}],
            }).encode()

        original = resolver._get
        resolver._get = fake_get
        try:
            result = resolver.github_candidate("foo")
        finally:
            resolver._get = original
        self.assertIsNone(result)
        self.assertFalse(any("evil" in url for url in calls), calls)

    def test_non_exact_github_pick_is_flagged(self):
        import json as json_module

        def fake_get(url, accept="application/vnd.github+json", token=None):
            if "search/repositories" in url:
                return json_module.dumps({"items": [
                    {"full_name": "someone/foo-fork", "stargazers_count": 1},
                ]}).encode()
            return json_module.dumps({
                "tag_name": "v1",
                "assets": [{"name": "foo-linux-x86_64.tar.gz", "size": 100,
                            "browser_download_url": "https://example.test/foo.tar.gz"}],
            }).encode()

        original = resolver._get
        resolver._get = fake_get
        try:
            result = resolver.github_candidate("foo")
        finally:
            resolver._get = original
        assert result is not None
        self.assertFalse(result["exact"])

    def test_malformed_payloads_degrade_instead_of_crashing(self):
        import json as json_module
        original = resolver._get
        try:
            for payload in (b"[1]", b'{"results": [1, "x"]}', b'{"items": ["x"]}'):
                resolver._get = lambda url, accept="", token=None, p=payload: p
                self.assertEqual(resolver.aur_candidates("foo"), [])
                self.assertIsNone(resolver.github_candidate("foo"))
        finally:
            resolver._get = original

    def test_empty_name_fails_closed(self):
        with self.assertRaises(ValueError):
            resolver.resolve("!!!")


if __name__ == "__main__":
    unittest.main()
