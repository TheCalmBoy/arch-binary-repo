import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("add_aur_package", SCRIPTS / "add-aur-package.py")
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)

WHITELIST = "*\n!.gitignore\n!.SRCINFO\n!PKGBUILD\n"


class UnignoreTests(unittest.TestCase):
    def test_our_files_are_claimed_from_a_whitelist_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / ".gitignore").write_text(WHITELIST, encoding="utf-8")
            module.unignore(folder, "package.toml", "RATIONALE.md")
            content = (folder / ".gitignore").read_text(encoding="utf-8")
            self.assertIn("!package.toml", content)
            self.assertIn("!RATIONALE.md", content)

    def test_running_twice_changes_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / ".gitignore").write_text(WHITELIST, encoding="utf-8")
            module.unignore(folder, "package.toml")
            once = (folder / ".gitignore").read_text(encoding="utf-8")
            module.unignore(folder, "package.toml")
            self.assertEqual((folder / ".gitignore").read_text(encoding="utf-8"), once)

    def test_a_package_without_a_snapshot_ignore_is_untouched(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            module.unignore(folder, "package.toml")
            self.assertFalse((folder / ".gitignore").exists())


if __name__ == "__main__":
    unittest.main()
