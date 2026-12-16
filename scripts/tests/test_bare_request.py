import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("package_intake", SCRIPTS / "package-intake.py")
assert SPEC is not None and SPEC.loader is not None
intake = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = intake
SPEC.loader.exec_module(intake)


class BareRequestTests(unittest.TestCase):
    def fields_for(self, title, body):
        with tempfile.TemporaryDirectory() as temporary:
            event = Path(temporary) / "event.json"
            event.write_text(json.dumps({"issue": {"title": title, "body": body}}), encoding="utf-8")
            previous = os.environ.get("GITHUB_EVENT_PATH")
            os.environ["GITHUB_EVENT_PATH"] = str(event)
            try:
                return intake.fields()
            finally:
                if previous is None:
                    os.environ.pop("GITHUB_EVENT_PATH", None)
                else:
                    os.environ["GITHUB_EVENT_PATH"] = previous

    def test_a_one_word_body_is_the_name(self):
        self.assertEqual(self.fields_for("hiddify", "hiddify\n")["pkgbase"], "hiddify")

    def test_the_title_is_used_when_the_body_is_empty(self):
        self.assertEqual(self.fields_for("pulse download manager", "")["pkgbase"],
                         "pulse download manager")

    def test_the_form_headings_still_win(self):
        body = "### Package name\ngraftcp\n\n### Source type\nAUR package\n"
        result = self.fields_for("Add package: graftcp", body)
        self.assertEqual(result["pkgbase"], "graftcp")
        self.assertEqual(result["source_type"], "AUR package")


if __name__ == "__main__":
    unittest.main()
