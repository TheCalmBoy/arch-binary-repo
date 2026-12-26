import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("repair_build_failure", SCRIPTS / "repair-build-failure.py")
repair_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = repair_module
SPEC.loader.exec_module(repair_module)

PKGBUILD = """pkgname=graftcp
pkgver=0.11.1
pkgrel=1
arch=('x86_64')
depends=('glibc')
makedepends=('go')

build() {
  make
}
"""

SRCINFO = """pkgbase = graftcp
\tpkgver = 0.11.1
\tarch = x86_64
\tdepends = glibc
\tsha256sums = SKIP

pkgname = graftcp
"""

GO_LTO_FAILURE = """==> Starting build()...
github.com/hmgle/graftcp/local/cmd/mgraftcp: disallowed LTO section ".gnu.debuglto_.debug_info" in #cgo LDFLAGS
make: *** [Makefile:171: local/graftcp] Error 1
==> ERROR: A failure occurred in build().
"""

UNKNOWN_FAILURE = """==> ERROR: A failure occurred in build().
src/main.c:12:3: error: 'foo' undeclared
"""


class SignatureTests(unittest.TestCase):
    def test_go_cgo_lto_failure_is_recognised(self):
        kind, value, explanation = repair_module.matched_repair(GO_LTO_FAILURE)
        self.assertEqual((kind, value), ("option", "!lto"))
        self.assertIn("LTO", explanation)

    def test_missing_setuptools_backend_is_recognised(self):
        log = ("ERROR Backend 'setuptools.build_meta' is not available.\n"
               "ModuleNotFoundError: No module named 'setuptools'\n"
               "==> ERROR: A failure occurred in build().\n")
        kind, value, explanation = repair_module.matched_repair(log)
        self.assertEqual((kind, value), ("makedepends", "python-setuptools"))
        self.assertIn("--no-isolation", explanation)

    def test_missing_uuid_extensions_ignores_the_benchmark_test(self):
        log = ("ModuleNotFoundError: No module named 'uuid_extensions'\n"
               "==> ERROR: A failure occurred in check().\n")
        kind, value, explanation = repair_module.matched_repair(log)
        self.assertEqual((kind, value), ("pytest-ignore", "test_benchmarks.py"))
        self.assertIn("uuid_extensions", explanation)

    def test_compiler_lto_crash_is_recognised(self):
        kind, value, _ = repair_module.matched_repair("lto1: fatal error: internal error")
        self.assertEqual((kind, value), ("option", "!lto"))

    def test_unknown_failure_is_not_guessed(self):
        kind, value, explanation = repair_module.matched_repair(UNKNOWN_FAILURE)
        self.assertIsNone(kind)
        self.assertEqual(value, "")
        self.assertEqual(explanation, "")


class OptionEditingTests(unittest.TestCase):
    def test_adds_an_options_array_when_absent(self):
        text, changed = repair_module.add_build_option(PKGBUILD, "!lto")
        self.assertTrue(changed)
        self.assertIn("\noptions=('!lto')\n", text)
        self.assertLess(text.index("arch=('x86_64')"), text.index("options=('!lto')"))

    def test_merges_into_an_existing_options_array(self):
        text, changed = repair_module.add_build_option("options=('!strip' '!debug')\n", "!lto")
        self.assertTrue(changed)
        self.assertEqual(text, "options=('!strip' '!debug' '!lto')\n")

    def test_existing_option_is_left_alone(self):
        text, changed = repair_module.add_build_option("options=(!lto)\n", "!lto")
        self.assertFalse(changed)
        self.assertEqual(text, "options=(!lto)\n")

    def test_missing_anchor_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "no arch= or pkgrel= line"):
            repair_module.add_build_option("pkgname=broken\n", "!lto")

    def test_srcinfo_option_is_added_once(self):
        text, changed = repair_module.add_srcinfo_option(SRCINFO, "!lto")
        self.assertTrue(changed)
        self.assertIn("\toptions = !lto", text)
        again, changed_again = repair_module.add_srcinfo_option(text, "!lto")
        self.assertFalse(changed_again)
        self.assertEqual(again, text)


class MakedependEditingTests(unittest.TestCase):
    def test_appends_to_an_existing_array(self):
        text, changed = repair_module.add_makedepend("makedepends=('python-build' 'python-wheel')\n", "python-setuptools")
        self.assertTrue(changed)
        self.assertEqual(text, "makedepends=('python-build' 'python-wheel' 'python-setuptools')\n")

    def test_creates_the_array_when_absent(self):
        text, changed = repair_module.add_makedepend("arch=('any')\n", "python-setuptools")
        self.assertTrue(changed)
        self.assertIn("makedepends=('python-setuptools')", text)

    def test_existing_dependency_is_left_alone(self):
        text, changed = repair_module.add_makedepend("makedepends=(python-setuptools)\n", "python-setuptools")
        self.assertFalse(changed)

    def test_srcinfo_makedepend_is_added_once(self):
        text, changed = repair_module.add_srcinfo_makedepend(SRCINFO, "python-setuptools")
        self.assertTrue(changed)
        self.assertIn("\tmakedepends = python-setuptools", text)
        again, changed_again = repair_module.add_srcinfo_makedepend(text, "python-setuptools")
        self.assertFalse(changed_again)


class RepairTests(unittest.TestCase):
    def write_package(self, root, pkgbuild=PKGBUILD, srcinfo=SRCINFO):
        folder = Path(root) / "packages" / "graftcp"
        folder.mkdir(parents=True)
        (folder / "PKGBUILD").write_text(pkgbuild, encoding="utf-8")
        (folder / ".SRCINFO").write_text(srcinfo, encoding="utf-8")
        return folder

    def test_repairs_a_known_failure_in_place(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = self.write_package(temporary)
            original = repair_module.ROOT
            repair_module.ROOT = Path(temporary)
            try:
                result = repair_module.repair("graftcp", GO_LTO_FAILURE)
            finally:
                repair_module.ROOT = original
            self.assertTrue(result["repaired"], result)
            self.assertEqual(result["value"], "!lto")
            self.assertIn("options=('!lto')", (folder / "PKGBUILD").read_text(encoding="utf-8"))
            self.assertIn("options = !lto", (folder / ".SRCINFO").read_text(encoding="utf-8"))

    def test_repairs_a_missing_setuptools_backend(self):
        log = "ERROR Backend 'setuptools.build_meta' is not available.\nNo module named 'setuptools'\n"
        with tempfile.TemporaryDirectory() as temporary:
            folder = self.write_package(
                temporary,
                pkgbuild="pkgname=python-tool\npkgver=1.0\npkgrel=1\narch=('any')\nmakedepends=('python-build' 'python-wheel')\n",
                srcinfo="pkgbase = python-tool\n\tpkgver = 1.0\n\tarch = any\n\tmakedepends = python-build\n\n",
            )
            original = repair_module.ROOT
            repair_module.ROOT = Path(temporary)
            try:
                result = repair_module.repair("graftcp", log)
            finally:
                repair_module.ROOT = original
            self.assertTrue(result["repaired"], result)
            self.assertEqual(result["kind"], "makedepends")
            self.assertIn("python-setuptools", (folder / "PKGBUILD").read_text(encoding="utf-8"))
            self.assertIn("makedepends = python-setuptools", (folder / ".SRCINFO").read_text(encoding="utf-8"))

    def test_unknown_failure_changes_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = self.write_package(temporary)
            original = repair_module.ROOT
            repair_module.ROOT = Path(temporary)
            try:
                result = repair_module.repair("graftcp", UNKNOWN_FAILURE)
            finally:
                repair_module.ROOT = original
            self.assertFalse(result["repaired"])
            self.assertEqual((folder / "PKGBUILD").read_text(encoding="utf-8"), PKGBUILD)

    def test_already_patched_recipe_reports_llm_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            self.write_package(temporary, pkgbuild=PKGBUILD.replace("arch=('x86_64')", "arch=('x86_64')\noptions=('!lto')"),
                                srcinfo=SRCINFO.replace("\tarch = x86_64", "\tarch = x86_64\n\toptions = !lto"))
            original = repair_module.ROOT
            repair_module.ROOT = Path(temporary)
            try:
                result = repair_module.repair("graftcp", GO_LTO_FAILURE)
            finally:
                repair_module.ROOT = original
            self.assertFalse(result["repaired"])
            self.assertIn("LLM fallback required", result["reason"])

    def test_both_known_failures_are_repaired_in_one_pass(self):
        log = GO_LTO_FAILURE + "Backend 'setuptools.build_meta' is not available\n"
        with tempfile.TemporaryDirectory() as temporary:
            folder = self.write_package(temporary)
            original = repair_module.ROOT
            repair_module.ROOT = Path(temporary)
            try:
                result = repair_module.repair("graftcp", log)
            finally:
                repair_module.ROOT = original
            self.assertTrue(result["repaired"], result)
            self.assertEqual([entry["value"] for entry in result["repairs"]],
                             ["!lto", "python-setuptools"])
            pkgbuild = (folder / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn("options=('!lto')", pkgbuild)
            self.assertIn("python-setuptools", pkgbuild)

    def test_versioned_makedepend_adoption_satisfies_verification(self):
        # PKGBUILD already carries python-setuptools>=68 (adopted), only
        # .SRCINFO lacks the entry: the repair must verify against the
        # bare name like repairs.py, not exact-string, or it falls
        # through to the LLM despite the recipe being correct.
        log = "ERROR Backend 'setuptools.build_meta' is not available.\n"
        with tempfile.TemporaryDirectory() as temporary:
            folder = self.write_package(
                temporary,
                pkgbuild=("pkgname=python-tool\npkgver=1.0\npkgrel=1\n"
                          "arch=('any')\n"
                          "makedepends=('python-build' 'python-setuptools>=68')\n"),
                srcinfo=("pkgbase = python-tool\n\tpkgver = 1.0\n"
                         "\tarch = any\n\tmakedepends = python-build\n\n"),
            )
            original = repair_module.ROOT
            repair_module.ROOT = Path(temporary)
            try:
                result = repair_module.repair("graftcp", log)
            finally:
                repair_module.ROOT = original
            self.assertTrue(result["repaired"], result)
            self.assertIn("python-setuptools>=68",
                          (folder / "PKGBUILD").read_text(encoding="utf-8"))
            self.assertIn("makedepends = python-setuptools",
                          (folder / ".SRCINFO").read_text(encoding="utf-8"))

    def test_missing_recipe_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            original = repair_module.ROOT
            repair_module.ROOT = Path(temporary)
            try:
                result = repair_module.repair("absent", GO_LTO_FAILURE)
            finally:
                repair_module.ROOT = original
            self.assertFalse(result["repaired"])
            self.assertIn("missing recipe files", result["reason"])



class HardeningTests(unittest.TestCase):
    def test_signature_in_passing_output_does_not_repair(self):
        for log in ("test_setuptools PASSED No module named 'setuptools'\n",
                    'echo "No module named \'setuptools\'"\n',
                    "docs mention the disallowed LTO section here\n"):
            self.assertEqual(repair_module.matched_repairs(log), [], log)

    def test_multiline_options_repair_end_to_end_with_side_effects(self):
        pkgbuild = PKGBUILD.replace("makedepends=('go')",
                                    "makedepends=('go')\noptions=(\n  '!strip'\n)")
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "packages" / "graftcp"
            folder.mkdir(parents=True)
            (folder / "PKGBUILD").write_text(pkgbuild, encoding="utf-8")
            (folder / ".SRCINFO").write_text(SRCINFO, encoding="utf-8")
            original = repair_module.ROOT
            repair_module.ROOT = Path(temporary)
            try:
                result = repair_module.repair("graftcp", GO_LTO_FAILURE)
            finally:
                repair_module.ROOT = original
            self.assertTrue(result["repaired"], result)
            text = (folder / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn("!lto", text)
            self.assertIn("!strip", text)
            self.assertTrue((folder / "RATIONALE.md").is_file())
            self.assertIn("!lto", (folder / "repairs.toml").read_text(encoding="utf-8"))

    def test_pytest_ignore_repair_end_to_end(self):
        pkgbuild = PKGBUILD + "\ncheck() {\n  # pytest is great\n  pytest tests/\n}\n"
        log = "ModuleNotFoundError: No module named 'uuid_extensions'\n"
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "packages" / "graftcp"
            folder.mkdir(parents=True)
            (folder / "PKGBUILD").write_text(pkgbuild, encoding="utf-8")
            (folder / ".SRCINFO").write_text(SRCINFO, encoding="utf-8")
            original = repair_module.ROOT
            repair_module.ROOT = Path(temporary)
            try:
                result = repair_module.repair("graftcp", log)
            finally:
                repair_module.ROOT = original
            self.assertTrue(result["repaired"], result)
            self.assertIn("pytest tests/ --ignore=tests/test_benchmarks.py",
                          (folder / "PKGBUILD").read_text(encoding="utf-8"))

if __name__ == "__main__":
    unittest.main()
