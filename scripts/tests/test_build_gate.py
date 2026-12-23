import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import build_gate  # noqa: E402

REPO = SCRIPTS.parent


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name) / "pkg"
        shutil.copytree(REPO / "packages" / "graftcp", self.folder)

    def tearDown(self):
        self.temp.cleanup()

    def test_editing_a_reason_does_not_change_the_digest(self):
        before = build_gate.recipe_digest(self.folder)
        (self.folder / "RATIONALE.md").write_text("## why\nbecause\n", encoding="utf-8")
        self.assertEqual(build_gate.recipe_digest(self.folder), before)

    def test_release_tracking_metadata_is_ignored(self):
        before = build_gate.recipe_digest(self.folder)
        metadata = self.folder / "package.toml"
        metadata.write_text(metadata.read_text(encoding="utf-8") + 'note = "x"\n', encoding="utf-8")
        self.assertEqual(build_gate.recipe_digest(self.folder), before)

    def test_editing_the_recipe_changes_the_digest(self):
        before = build_gate.recipe_digest(self.folder)
        pkgbuild = self.folder / "PKGBUILD"
        pkgbuild.write_text(pkgbuild.read_text(encoding="utf-8") + "\n# tweak\n", encoding="utf-8")
        self.assertNotEqual(build_gate.recipe_digest(self.folder), before)


class GateTests(unittest.TestCase):
    def entries(self, pkgbase, digest, version="0.11.1-1"):
        return [{"pkgbase": pkgbase, "name": pkgbase, "version": version, "recipe_hash": digest}]

    def test_unpublished_package_builds(self):
        needed, reason = build_gate.needs_build("graftcp", "http://unused", entries=[])
        self.assertTrue(needed)
        self.assertIn("not published", reason)

    def test_matching_hash_and_version_skips(self):
        folder = REPO / "packages" / "graftcp"
        digest = build_gate.recipe_digest(folder)
        with mock.patch.object(build_gate, "latest_aur_version", return_value="0.11.1-1"):
            needed, reason = build_gate.needs_build("graftcp", "http://unused",
                                                    entries=self.entries("graftcp", digest))
        self.assertFalse(needed)
        self.assertEqual(reason, "unchanged")

    def test_changed_hash_builds(self):
        needed, reason = build_gate.needs_build("graftcp", "http://unused",
                                                entries=self.entries("graftcp", "0" * 64))
        self.assertTrue(needed)
        self.assertEqual(reason, "recipe changed")

    def test_new_upstream_version_builds(self):
        digest = build_gate.recipe_digest(REPO / "packages" / "graftcp")
        with mock.patch.object(build_gate, "latest_aur_version", return_value="0.12.0-1"):
            needed, reason = build_gate.needs_build("graftcp", "http://unused",
                                                    entries=self.entries("graftcp", digest))
        self.assertTrue(needed)
        self.assertEqual(reason, "AUR version changed")

    def test_force_always_builds(self):
        needed, reason = build_gate.needs_build("graftcp", "http://unused", force=True, entries=[])
        self.assertTrue(needed)
        self.assertEqual(reason, "forced")


if __name__ == "__main__":
    unittest.main()


class PairedRecipeTests(unittest.TestCase):
    """The exact-pinned omni pair must bump together or not at all."""

    def make_pair(self, root, gateway, gui):
        for name, (pkgrel, commit) in (("omniroute-rust", gateway),
                                       ("omniroute-rust-gui", gui)):
            folder = root / "packages" / name
            folder.mkdir(parents=True)
            (folder / "PKGBUILD").write_text(
                f"pkgver=1.2.3\npkgrel={pkgrel}\n_commit={commit}\n",
                encoding="utf-8")

    def test_matched_pair_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_pair(Path(tmp), (30, "abc123"), (30, "abc123"))
            self.assertIsNone(build_gate.paired_recipe_mismatch(tmp))

    def test_one_sided_pkgrel_bump_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_pair(Path(tmp), (31, "abc123"), (30, "abc123"))
            self.assertIn("do not match",
                          build_gate.paired_recipe_mismatch(tmp))

    def test_same_pkgrel_different_commit_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_pair(Path(tmp), (30, "abc123"), (30, "def456"))
            self.assertIn("do not match",
                          build_gate.paired_recipe_mismatch(tmp))

    def test_shipped_recipes_are_a_matched_pair(self):
        self.assertIsNone(build_gate.paired_recipe_mismatch())
