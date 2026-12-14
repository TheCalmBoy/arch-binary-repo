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
        option, explanation = repair_module.matched_repair(GO_LTO_FAILURE)
        self.assertEqual(option, "!lto")
        self.assertIn("LTO", explanation)

    def test_compiler_lto_crash_is_recognised(self):
        self.assertEqual(repair_module.matched_repair("lto1: fatal error: internal error")[0], "!lto")

    def test_unknown_failure_is_not_guessed(self):
        option, explanation = repair_module.matched_repair(UNKNOWN_FAILURE)
        self.assertIsNone(option)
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
            self.assertEqual(result["option"], "!lto")
            self.assertIn("options=('!lto')", (folder / "PKGBUILD").read_text(encoding="utf-8"))
            self.assertIn("options = !lto", (folder / ".SRCINFO").read_text(encoding="utf-8"))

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

    def test_already_patched_recipe_reports_needs_human(self):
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
            self.assertIn("needs a human", result["reason"])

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


if __name__ == "__main__":
    unittest.main()
