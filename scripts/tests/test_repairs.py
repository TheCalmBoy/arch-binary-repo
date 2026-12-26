import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import aur_snapshot  # noqa: E402
import build_gate  # noqa: E402
import repairs  # noqa: E402

REPO = SCRIPTS.parent
PKGBUILD = "pkgname=tool\npkgver=1.0\npkgrel=1\narch=('x86_64')\n"
SRCINFO = "pkgbase = tool\n\tpkgver = 1.0\n\tarch = x86_64\n\npkgname = tool\n"


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_a_repair_is_recorded_once(self):
        self.assertTrue(repairs.record(self.folder, "option", "!lto", "no LTO"))
        self.assertFalse(repairs.record(self.folder, "option", "!lto", "no LTO"))
        self.assertEqual([entry["value"] for entry in repairs.load(self.folder)], ["!lto"])

    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(repairs.RepairError):
            repairs.record(self.folder, "sed", "s/x/y/")

    def test_an_unrecorded_package_has_no_repairs(self):
        self.assertEqual(repairs.load(self.folder), [])

    def test_a_malformed_record_is_refused(self):
        (self.folder / repairs.REPAIRS_NAME).write_text('[[repair]]\nkind = "magic"\nvalue = "x"\n',
                                                        encoding="utf-8")
        with self.assertRaisesRegex(repairs.RepairError, "unsupported repair kind"):
            repairs.load(self.folder)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        (self.folder / "PKGBUILD").write_text(PKGBUILD, encoding="utf-8")
        (self.folder / ".SRCINFO").write_text(SRCINFO, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_an_option_repair_reaches_both_files(self):
        repairs.record(self.folder, "option", "!lto")
        applied = repairs.apply(self.folder)
        self.assertEqual(applied, ["option:!lto"])
        self.assertIn("options=('!lto')", (self.folder / "PKGBUILD").read_text(encoding="utf-8"))
        self.assertIn("\toptions = !lto", (self.folder / ".SRCINFO").read_text(encoding="utf-8"))

    def test_a_makedepend_repair_reaches_both_files(self):
        repairs.record(self.folder, "makedepends", "python-setuptools")
        self.assertEqual(repairs.apply(self.folder), ["makedepends:python-setuptools"])
        self.assertIn("makedepends=('python-setuptools')", (self.folder / "PKGBUILD").read_text(encoding="utf-8"))
        self.assertIn("\tmakedepends = python-setuptools", (self.folder / ".SRCINFO").read_text(encoding="utf-8"))

    def test_a_pytest_ignore_repair_edits_only_the_pkgbuild(self):
        (self.folder / "PKGBUILD").write_text(
            PKGBUILD + "\ncheck() {\n  local pytest_options=(\n    -vv\n  )\n"
            "  python -m pytest \"${pytest_options[@]}\" tests\n}\n", encoding="utf-8")
        repairs.record(self.folder, "pytest-ignore", "test_benchmarks.py")
        self.assertEqual(repairs.apply(self.folder), ["pytest-ignore:test_benchmarks.py"])
        self.assertIn("--ignore=tests/test_benchmarks.py",
                      (self.folder / "PKGBUILD").read_text(encoding="utf-8"))
        self.assertEqual(repairs.apply(self.folder), [])

    def test_applying_twice_changes_nothing(self):
        repairs.record(self.folder, "option", "!lto")
        repairs.apply(self.folder)
        self.assertEqual(repairs.apply(self.folder), [])


class FingerprintTests(unittest.TestCase):
    def files(self, pkgver="1.0", patch=b"one"):
        return {"PKGBUILD": f"pkgname=tool\npkgver={pkgver}\npkgrel=1\n".encode(), "fix.patch": patch}

    def test_a_version_bump_changes_the_fingerprint(self):
        self.assertNotEqual(aur_snapshot.snapshot_fingerprint(self.files("1.0")),
                            aur_snapshot.snapshot_fingerprint(self.files("1.1")))

    def test_an_aux_file_change_changes_the_fingerprint(self):
        self.assertNotEqual(aur_snapshot.snapshot_fingerprint(self.files(patch=b"one")),
                            aur_snapshot.snapshot_fingerprint(self.files(patch=b"two")))

    def test_a_repair_in_the_pkgbuild_does_not_change_the_fingerprint(self):
        base = self.files()
        repaired = dict(base, PKGBUILD=base["PKGBUILD"] + b"options=('!lto')\n")
        self.assertEqual(aur_snapshot.snapshot_fingerprint(base),
                         aur_snapshot.snapshot_fingerprint(repaired))

    def test_a_pkgbuild_fix_without_pkgrel_bump_changes_the_fingerprint(self):
        base = self.files()
        fixed = dict(base, PKGBUILD=base["PKGBUILD"] + b"depends=('openssl')\n")
        self.assertNotEqual(aur_snapshot.snapshot_fingerprint(base),
                            aur_snapshot.snapshot_fingerprint(fixed))

    def test_a_srcinfo_change_changes_the_fingerprint(self):
        base = dict(self.files(), **{".SRCINFO": b"pkgbase = tool\n\tdepends = glibc\n"})
        changed = dict(base, **{".SRCINFO": b"pkgbase = tool\n\tdepends = openssl\n"})
        self.assertNotEqual(aur_snapshot.snapshot_fingerprint(base),
                            aur_snapshot.snapshot_fingerprint(changed))

    def test_our_own_files_are_not_fingerprinted(self):
        base = self.files()
        with_owned = dict(base, **{"RATIONALE.md": b"ours", "repairs.toml": b"ours",
                                   "package.toml": b"ours", ".snapshot.sha256": b"ours"})
        self.assertEqual(aur_snapshot.snapshot_fingerprint(base),
                         aur_snapshot.snapshot_fingerprint(with_owned))

    def test_a_reason_with_a_newline_round_trips(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            repairs.record(folder, "option", "!lto", 'one\ntwo "quoted"')
            self.assertEqual(repairs.load(folder)[0]["reason"], 'one\ntwo "quoted"')

    def test_the_lock_round_trips(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            self.assertIsNone(aur_snapshot.read_lock(folder))
            aur_snapshot.write_lock(folder, "abc")
            self.assertEqual(aur_snapshot.read_lock(folder), "abc")


class GateIgnoresOwnedFilesTests(unittest.TestCase):
    def test_repairs_and_the_lock_do_not_count_as_recipe_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "pkg"
            shutil.copytree(REPO / "packages" / "graftcp", folder)
            before = build_gate.recipe_digest(folder)
            repairs.record(folder, "option", "!lto")
            aur_snapshot.write_lock(folder, "deadbeef")
            self.assertEqual(build_gate.recipe_digest(folder), before)


if __name__ == "__main__":
    unittest.main()
