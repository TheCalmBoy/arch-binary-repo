"""Wiring tests for the camoufox -> camoucat -> camoucore chain.

python-camoufox 0.5.11 is a deprecation shim importing
camoucore.camoufox and requiring camoucat>=0.5.10; camoucat pins one
exact camoucore; camoucore pins myuri and needs several python
packages Arch does not ship. These tests pin that whole closure to
the catalog so a future bump cannot silently break the chain again
(the 2026-12-26 audit found camoufox signed but uninstallable-in-
practice because none of it existed).
"""

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import catalog_allowlist  # noqa: E402


class CamouChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = catalog_allowlist.load_catalog(ROOT)["packages"]

    def depends(self, pkgbase):
        return self.catalog[pkgbase]["parsed"]["global"].get("depends", [])

    def version(self, pkgbase):
        entry = self.catalog[pkgbase]["pkgnames"][pkgbase]
        return entry["pkgver"]

    def test_chain_packages_exist(self):
        for name in ("python-camoufox", "python-camoucat", "python-camoucore",
                     "python-fpgen", "python-myuri", "python-cursory",
                     "python-screeninfo", "python-language-tags",
                     "python-inquirer", "python-readchar",
                     "python-ua-parser", "python-ua-parser-builtins"):
            self.assertIn(name, self.catalog, name)

    def test_camoufox_depends_on_camoucat(self):
        self.assertIn("python-camoucat", self.depends("python-camoufox"))

    def test_camoucat_pins_exact_camoucore_in_catalog(self):
        pins = [d for d in self.depends("python-camoucat")
                if d.startswith("python-camoucore")]
        self.assertEqual(pins, [f"python-camoucore={self.version('python-camoucore')}"])

    def test_camoucore_pins_exact_myuri_in_catalog(self):
        pins = [d for d in self.depends("python-camoucore")
                if d.startswith("python-myuri")]
        self.assertEqual(pins, [f"python-myuri={self.version('python-myuri')}"])

    def test_camoucore_missing_from_arch_deps_are_in_catalog(self):
        # Direct deps Arch official does not ship (verified 2026-12-26);
        # each must resolve from this repo or camoucore is uninstallable.
        for dep in ("python-screeninfo", "python-language-tags",
                    "python-inquirer", "python-fpgen", "python-ua-parser"):
            self.assertIn(dep, self.depends("python-camoucore"))
            self.assertIn(dep, self.catalog)

    def test_transitive_missing_deps_are_in_catalog(self):
        self.assertIn("python-readchar", self.depends("python-inquirer"))
        self.assertIn("python-readchar", self.catalog)
        self.assertIn("python-ua-parser-builtins",
                      self.depends("python-ua-parser"))
        self.assertIn("python-ua-parser-builtins", self.catalog)
        cursory = [d for d in self.depends("python-myuri")
                   if d.startswith("python-cursory")]
        self.assertTrue(cursory)
        self.assertIn("python-cursory", self.catalog)

    def test_camoucat_satisfies_camoufox_floor(self):
        # camoufox 0.5.11 Requires-Dist camoucat>=0.5.10; repairs are
        # bare names, so this test is the only machine check of it.
        ver = tuple(int(x) for x in self.version("python-camoucat").split("."))
        self.assertGreaterEqual(ver, (0, 5, 10))

    def test_playwright_ceiling_residual_is_documented(self):
        # camoucore requires playwright<1.63, Arch ships 1.66: the
        # bound is relaxed deliberately and must stay documented,
        # never silently dropped or claimed working.
        text = (ROOT / "packages/python-camoucore/PKGBUILD").read_text(
            encoding="utf-8")
        self.assertIn("playwright<1.63", text)
        self.assertIn("KNOWN RESIDUAL", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("launch is broken against Arch python-playwright",
                      readme)

    def test_no_dependency_cycle_ua_parser(self):
        # ua-parser imports its builtins dataset at import time; the
        # dataset package must not depend back (AUR recipe does).
        self.assertNotIn("python-ua-parser",
                         self.depends("python-ua-parser-builtins"))


if __name__ == "__main__":
    unittest.main()
