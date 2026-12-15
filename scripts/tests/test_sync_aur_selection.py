import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("sync_aur", SCRIPTS / "sync-aur.py")
assert SPEC is not None and SPEC.loader is not None
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)

sys.path.insert(0, str(SCRIPTS))
from aur_snapshot import OWNED_FILES  # noqa: E402


class SnapshotSelectionTests(unittest.TestCase):
    def test_our_own_files_are_not_part_of_the_snapshot_comparison(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "PKGBUILD").write_text("pkgname=x\n", encoding="utf-8")
            (folder / "package.toml").write_text('pkgbase = "x"\n', encoding="utf-8")
            (folder / "RATIONALE.md").write_text("why\n", encoding="utf-8")
            # files_below maps each kept file to its bytes for comparison.
            self.assertEqual(set(module.files_below(folder, set(OWNED_FILES))), {"PKGBUILD"})

    def test_owned_files_cover_both_of_our_files(self):
        self.assertIn("package.toml", OWNED_FILES)
        self.assertIn("RATIONALE.md", OWNED_FILES)


if __name__ == "__main__":
    unittest.main()
