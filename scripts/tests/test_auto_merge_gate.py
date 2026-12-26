import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("auto_merge_gate", SCRIPTS / "auto-merge-gate.py")
gate = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = gate
spec.loader.exec_module(gate)


def pr(**overrides):
    base = {
        "user": {"login": "github-actions[bot]"},
        "base": {"ref": "main"},
        "head": {"sha": "abc", "repo": {"full_name": "o/r"}},
        "labels": [],
        "_repo": "o/r",
    }
    base.update(overrides)
    return base


def files(patch="+pkgver=1.1\n-pkgver=1.0\n", name="packages/foo/PKGBUILD"):
    return [{"filename": name, "status": "modified", "patch": patch}]


class DecideTests(unittest.TestCase):
    def test_a_clean_bot_package_pr_merges(self):
        decision = gate.decide(pr(), files(), "package-intake/issue-7", "abc")
        self.assertTrue(decision["merge"])
        self.assertEqual(decision["pkgbase"], "foo")
        self.assertEqual(decision["issue_number"], "7")

    def test_a_human_author_is_held(self):
        decision = gate.decide(pr(user={"login": "someone"}), files(), "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])
        self.assertIn("not the automation bot", decision["reasons"][0])

    def test_a_stale_head_is_held(self):
        decision = gate.decide(pr(), files(), "automation/aur-recipe-updates", "different")
        self.assertFalse(decision["merge"])

    def test_outside_packages_is_held(self):
        decision = gate.decide(pr(), files(name="scripts/evil.py"), "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])
        self.assertIn("outside packages/", decision["reasons"][0])

    def test_an_install_scriptlet_is_held(self):
        decision = gate.decide(
            pr(), files(patch="+install=foo.install\n"), "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])

    def test_a_new_source_host_is_held(self):
        patch = "-source=(https://old.example/foo.tar.gz)\n+source=(https://new.example/foo.tar.gz)\n"
        decision = gate.decide(pr(), files(patch=patch), "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])
        self.assertIn("new source host", decision["reasons"][0])

    def test_a_new_package_introduces_its_source_host(self):
        added = [{"filename": "packages/foo/PKGBUILD", "status": "added",
                  "patch": "+source=(https://github.com/o/foo/releases/download/v1/foo.tar.gz)\n"}]
        decision = gate.decide(pr(), added, "package-intake/issue-7", "abc")
        self.assertTrue(decision["merge"])

    def test_a_new_bin_package_providing_its_base_name_merges(self):
        added = [{"filename": "packages/ferricone-bin/PKGBUILD", "status": "added",
                  "patch": "+provides=('ferricone')\n+conflicts=('ferricone')\n"}]
        decision = gate.decide(pr(), added, "package-intake/issue-11", "abc")
        self.assertTrue(decision["merge"])

    def test_a_new_bin_package_providing_something_else_holds(self):
        added = [{"filename": "packages/ferricone-bin/PKGBUILD", "status": "added",
                  "patch": "+provides=('python')\n"}]
        decision = gate.decide(pr(), added, "package-intake/issue-11", "abc")
        self.assertFalse(decision["merge"])

    def test_a_version_bump_on_the_same_host_merges(self):
        patch = "-source=(https://example.com/foo-1.0.tar.gz)\n+source=(https://example.com/foo-1.1.tar.gz)\n"
        decision = gate.decide(pr(), files(patch=patch), "automation/aur-recipe-updates", "abc")
        self.assertTrue(decision["merge"])

    def test_the_hold_label_holds(self):
        decision = gate.decide(pr(labels=[{"name": "no-auto-merge"}]), files(),
                               "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])


if __name__ == "__main__":
    unittest.main()
