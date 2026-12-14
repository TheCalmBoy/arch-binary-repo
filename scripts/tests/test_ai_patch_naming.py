import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent

WHY = {
    "intent": "Keep the recipe behaviour and record the reasoning.",
    "decisions": [{"change": "no change", "reason": "the recipe already matches the evidence",
                   "evidence": "supplied package files"}],
    "rejected": [{"option": "rewrite package()", "reason": "no evidence supports a different layout"}],
    "risks": [],
}


def load_validator():
    spec = importlib.util.spec_from_file_location("validate_ai_patch_under_test", SCRIPTS / "validate-ai-patch.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class NamingAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def stage(self, source_pkg, target_pkg=None):
        target_pkg = target_pkg or source_pkg
        destination = self.root / "packages" / target_pkg
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(REPO / "packages" / source_pkg, destination)
        if target_pkg != source_pkg:
            for name in ("PKGBUILD", ".SRCINFO", "package.toml"):
                path = destination / name
                path.write_text(path.read_text(encoding="utf-8").replace(source_pkg, target_pkg), encoding="utf-8")
        return destination

    def apply(self, pkgbase, response):
        module = load_validator()
        setattr(module, "ROOT", self.root)
        path = self.root / "response.json"
        path.write_text(json.dumps(response), encoding="utf-8")
        argv = sys.argv
        sys.argv = ["validate-ai-patch.py", pkgbase, str(path)]
        try:
            module.main()
        finally:
            sys.argv = argv

    def response(self, pkgbase, rationale=WHY):
        pkgbuild = (self.root / "packages" / pkgbase / "PKGBUILD").read_text(encoding="utf-8")
        payload = {"status": "ok", "summary": "ok",
                   "changes": [{"path": f"packages/{pkgbase}/PKGBUILD", "content": pkgbuild}]}
        if rationale is not None:
            payload["rationale"] = rationale
        return payload

    def test_a_source_build_keeps_its_real_name_and_is_accepted(self):
        self.stage("graftcp")
        self.apply("graftcp", self.response("graftcp"))
        recorded = (self.root / "packages" / "graftcp" / "RATIONALE.md").read_text(encoding="utf-8")
        self.assertIn("no change", recorded)

    def test_an_upstream_binary_needs_the_bin_suffix(self):
        self.stage("pacz-bin", target_pkg="pacz")
        with self.assertRaises(SystemExit) as caught:
            self.apply("pacz", self.response("pacz"))
        self.assertIn("naming does not match its build method", str(caught.exception))

    def test_an_upstream_binary_with_the_suffix_is_accepted(self):
        self.stage("pacz-bin")
        self.apply("pacz-bin", self.response("pacz-bin"))

    def test_a_response_without_a_rationale_is_refused(self):
        self.stage("graftcp")
        with self.assertRaises(SystemExit) as caught:
            self.apply("graftcp", self.response("graftcp", rationale=None))
        self.assertIn("unusable rationale", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
