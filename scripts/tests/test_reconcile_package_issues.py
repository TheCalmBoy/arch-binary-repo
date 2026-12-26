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


class NameCleaningTests(unittest.TestCase):
    def test_empty_form_field_is_no_name_not_the_heading(self):
        for value in ("_No response_", "N/A", "n/a", ""):
            body = f"### Package name\n\n{value}\n\n### Source\n\nx\n"
            self.assertEqual(
                reconcile.request_name("Add package:", body), "x", value)
        self.assertEqual(reconcile.request_name(
            "Add package:", "### Package name\n"), "")

    def test_cleaning_matches_the_resolver(self):
        self.assertEqual(reconcile.candidate_pkgbases("Foo Linux"),
                         ["foo", "foo-bin"])
        self.assertEqual(reconcile.candidate_pkgbases("foo-bin"),
                         ["foo-bin", "foo"])
        self.assertEqual(
            reconcile.candidate_pkgbases("https://github.com/o/foo.git"),
            ["foo", "foo-bin"])
        status = {"packages": [{"pkgbase": "foo-bin", "version": "1-1"}]}
        self.assertIsNotNone(reconcile.done_entry(status, "Foo Linux"))
        status = {"packages": [{"pkgbase": "foo", "version": "1-1"}]}
        self.assertIsNotNone(reconcile.done_entry(status, "foo-bin"))

    def test_versionless_entry_is_not_proof(self):
        for version in (None, "", "not a version!"):
            status = {"packages": [{"pkgbase": "foo-bin", "version": version}]}
            self.assertIsNone(reconcile.done_entry(status, "foo"))


class DryRunTests(unittest.TestCase):
    def test_dry_run_semantics(self):
        for raw in ("true", "True", " TRUE ", "1", "yes", "on"):
            self.assertTrue(reconcile.parse_dry_run(raw), raw)
        for raw in ("false", "False", "0", "no", "off", ""):
            self.assertFalse(reconcile.parse_dry_run(raw), raw)
        with self.assertRaises(ValueError):
            reconcile.parse_dry_run("maybe")


class SweepTests(unittest.TestCase):
    def test_pagination_follows_link_headers_oldest_first(self):
        pages = {
            1: ([{"number": 1}], {"Link": '<https://api.github.com/repos/o/r/issues?page=2>; rel="next"'}),
            2: ([{"number": 2}], {}),
        }
        calls = []

        def fake_page(method, path, token, payload=None):
            calls.append(path)
            return pages[2 if "page=2" in path else 1]

        original = reconcile._api_page
        reconcile._api_page = fake_page
        try:
            issues = reconcile.list_open_issues("o/r", "t")
        finally:
            reconcile._api_page = original
        self.assertEqual([issue["number"] for issue in issues], [1, 2])
        self.assertIn("direction=asc", calls[0])

    def test_close_order_is_comment_close_then_labels(self):
        calls = []

        def fake_api(method, path, token, payload=None):
            calls.append((method, path))
            if method == "GET":
                return []
            return {}

        original = reconcile._api
        reconcile._api = fake_api
        try:
            reconcile._close_issue(
                "o/r", {"number": 7},
                {"pkgbase": "foo-bin", "version": "1-1"}, "t")
        finally:
            reconcile._api = original
        methods = [method for method, _ in calls]
        self.assertEqual(methods, ["GET", "POST", "PATCH", "DELETE", "DELETE"])


if __name__ == "__main__":
    unittest.main()
