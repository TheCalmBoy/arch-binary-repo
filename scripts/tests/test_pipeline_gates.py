import subprocess
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import build_gate  # noqa: E402


class ValidationGateTests(unittest.TestCase):
    def test_packages_are_validated_before_they_reach_the_artifact_dir(self):
        source = (SCRIPTS / "build-package.sh").read_text(encoding="utf-8")
        validate_at = source.index('validate-package.py" "$pkgbase"')
        copy_at = source.index('cp "$package" "$output_dir/"')
        self.assertLess(validate_at, copy_at,
                        "a package must be validated before it is copied where upload-artifact can see it")

    def test_publish_requires_a_successful_build(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/build-publish.yml").read_text(encoding="utf-8"))
        condition = workflow["jobs"]["publish"]["if"]
        self.assertIn("needs.build.result == 'success'", condition)
        self.assertNotIn("!= 'cancelled'", condition)


class DigestConvergenceTests(unittest.TestCase):
    def test_the_publisher_stores_the_digest_the_gate_compares(self):
        source = (SCRIPTS / "generate-dashboard.py").read_text(encoding="utf-8")
        self.assertIn("build_gate.recipe_digest(folder)", source)
        self.assertNotIn("path.name != \"package.toml\"", source,
                         "a second digest definition drifts from the gate and rebuilds packages forever")

    def test_an_empty_base_url_means_nothing_published(self):
        self.assertIsNone(build_gate.published_entries(""))


class FailureModeTests(unittest.TestCase):
    def run_script(self, name, *arguments):
        return subprocess.run([sys.executable, str(SCRIPTS / name), *arguments],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def test_sync_aur_refuses_to_rewrite_every_recipe_on_a_bare_run(self):
        result = self.run_script("sync-aur.py")
        self.assertEqual(result.returncode, 1)
        self.assertIn("usage: sync-aur.py --all", result.stderr)

    def test_scripts_report_usage_instead_of_a_traceback(self):
        for name, expected in [
            ("should-build.py", "usage: should-build.py"),
            ("restore-previous.py", "usage: restore-previous.py"),
            ("generate-dashboard.py", "usage: generate-dashboard.py"),
            ("build-matrix.py", "usage: build-matrix.py"),
            ("select-artifact.py", "no release JSON"),
            ("package-intake.py", "usage: package-intake.py"),
        ]:
            with self.subTest(script=name):
                result = self.run_script(name)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn(expected, result.stderr + result.stdout)


if __name__ == "__main__":
    unittest.main()
