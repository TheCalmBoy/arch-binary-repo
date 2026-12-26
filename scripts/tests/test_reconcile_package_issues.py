import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "reconcile_package_issues", SCRIPTS / "reconcile-package-issues.py")
reconcile = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = reconcile
spec.loader.exec_module(reconcile)

STATUS = {"packages": [
    {"pkgbase": "squirreldisk-bin", "version": "2.7.0-1"},
    {"pkgbase": "graftcp", "version": "0.11.1-1"},
]}


class RequestNameTests(unittest.TestCase):
    def test_the_form_field_wins(self):
        body = "### Package name\n\nsquirreldisk\n\n### Source type\n\nFigure it out\n"
        self.assertEqual(reconcile.request_name("Add package: x", body), "squirreldisk")

    def test_the_title_prefix_is_stripped(self):
        self.assertEqual(reconcile.request_name("Add package: graftcp", ""), "graftcp")


class DoneEntryTests(unittest.TestCase):
    def test_a_plain_name_matches_the_bin_package(self):
        entry = reconcile.done_entry(STATUS, "squirreldisk")
        self.assertEqual(entry["version"], "2.7.0-1")

    def test_an_unpublished_request_is_not_done(self):
        self.assertIsNone(reconcile.done_entry(STATUS, "ferricone"))


if __name__ == "__main__":
    unittest.main()
