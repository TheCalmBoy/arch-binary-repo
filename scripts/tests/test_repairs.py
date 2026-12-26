import hashlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import aur_snapshot  # noqa: E402
import build_gate  # noqa: E402
import recipe_edits
import repairs  # noqa: E402

REPO = SCRIPTS.parent
PKGBUILD = "pkgname=tool\npkgver=1.0\npkgrel=1\narch=('x86_64')\n"
SRCINFO = "pkgbase = tool\n\tpkgver = 1.0\n\tpkgrel = 1\n\tarch = x86_64\n\npkgname = tool\n"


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
        self.assertEqual(applied, ["option:!lto", "pkgrel:1->2"])
        self.assertIn("options=('!lto')", (self.folder / "PKGBUILD").read_text(encoding="utf-8"))
        self.assertIn("\toptions = !lto", (self.folder / ".SRCINFO").read_text(encoding="utf-8"))

    def test_a_makedepend_repair_reaches_both_files(self):
        repairs.record(self.folder, "makedepends", "python-setuptools")
        self.assertEqual(repairs.apply(self.folder), ["makedepends:python-setuptools", "pkgrel:1->2"])
        self.assertIn("makedepends=('python-setuptools')", (self.folder / "PKGBUILD").read_text(encoding="utf-8"))
        self.assertIn("\tmakedepends = python-setuptools", (self.folder / ".SRCINFO").read_text(encoding="utf-8"))

    def test_a_pytest_ignore_repair_edits_only_the_pkgbuild(self):
        (self.folder / "PKGBUILD").write_text(
            PKGBUILD + "\ncheck() {\n  local pytest_options=(\n    -vv\n  )\n"
            "  python -m pytest \"${pytest_options[@]}\" tests\n}\n", encoding="utf-8")
        repairs.record(self.folder, "pytest-ignore", "test_benchmarks.py")
        self.assertEqual(repairs.apply(self.folder), ["pytest-ignore:test_benchmarks.py", "pkgrel:1->2"])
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
            aur_snapshot.write_lock(folder, "a" * 64)
            self.assertEqual(aur_snapshot.read_lock(folder), "a" * 64)


class GateIgnoresOwnedFilesTests(unittest.TestCase):
    def test_repairs_and_the_lock_do_not_count_as_recipe_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "pkg"
            shutil.copytree(REPO / "packages" / "graftcp", folder)
            before = build_gate.recipe_digest(folder)
            repairs.record(folder, "option", "!lto")
            aur_snapshot.write_lock(folder, "d" * 64)
            self.assertEqual(build_gate.recipe_digest(folder), before)



class HardeningTests(unittest.TestCase):
    def test_symlinked_record_is_refused_not_followed(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            victim = folder / "victim.txt"; victim.write_text("keep", encoding="utf-8")
            (folder / "repairs.toml").symlink_to(victim)
            with self.assertRaises(repairs.RepairError):
                repairs.load(folder)
            with self.assertRaises(repairs.RepairError):
                repairs.record(folder, "option", "!lto")
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")

    def test_values_are_validated_per_kind(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            for kind, value in [("makedepends", "!lto"), ("makedepends", "-rf"),
                                ("option", "python-setuptools-x;evil"),
                                ("pytest-ignore", "glibc"),
                                ("pytest-ignore", "../test_x.py")]:
                with self.assertRaises(repairs.RepairError, msg=(kind, value)):
                    repairs.record(folder, kind, value)

    def test_multiline_array_repair_actually_lands(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "PKGBUILD").write_text(
                "pkgrel=1\narch=('x86_64')\noptions=(\n  '!strip'\n)\n"
                "makedepends=(\n  'go'\n)\n", encoding="utf-8")
            (folder / ".SRCINFO").write_text(
                "pkgbase = x\n\tpkgrel = 1\n\tarch = x86_64\n\n"
                "pkgname = x\n", encoding="utf-8")
            repairs.record(folder, "option", "!lto")
            repairs.record(folder, "makedepends", "python-setuptools")
            self.assertEqual(sorted(repairs.apply(folder)),
                             ["makedepends:python-setuptools", "option:!lto",
                              "pkgrel:1->2"])
            pkgbuild = (folder / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn("!lto", recipe_edits.effective_array(pkgbuild, "options"))
            self.assertIn("python-setuptools",
                          recipe_edits.effective_array(pkgbuild, "makedepends"))

    def test_missing_recipe_is_an_error_not_a_noop(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            repairs.record(folder, "option", "!lto")
            with self.assertRaises(repairs.RepairError):
                repairs.apply(folder)

    def test_fingerprint_stream_is_unambiguous_and_legacy_locks_match(self):
        left = {"a": b"x\0b\0y"}
        right = {"a": b"x", "b": b"y"}
        self.assertNotEqual(aur_snapshot.snapshot_fingerprint(left),
                            aur_snapshot.snapshot_fingerprint(right))
        legacy = aur_snapshot.legacy_snapshot_fingerprint(right)
        self.assertEqual(aur_snapshot.lock_matches(legacy, right), (True, True))
        current = aur_snapshot.snapshot_fingerprint(right)
        self.assertEqual(aur_snapshot.lock_matches(current, right), (True, False))

    def test_invalid_lock_is_rejected_and_corrupt_lock_reads_as_absent(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with self.assertRaises(ValueError):
                aur_snapshot.write_lock(folder, "abc")
            (folder / ".snapshot.sha256").write_text("garbage\n", encoding="utf-8")
            self.assertIsNone(aur_snapshot.read_lock(folder))


class DependsOverlayAdoptionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        (self.folder / "PKGBUILD").write_text(PKGBUILD, encoding="utf-8")
        (self.folder / ".SRCINFO").write_text(SRCINFO, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_a_depends_repair_reaches_both_files_and_bumps_pkgrel_once(self):
        repairs.record(self.folder, "depends", "python-playwright")
        self.assertEqual(repairs.apply(self.folder),
                         ["depends:python-playwright", "pkgrel:1->2"])
        self.assertIn("depends=('python-playwright')",
                      (self.folder / "PKGBUILD").read_text(encoding="utf-8"))
        srcinfo = (self.folder / ".SRCINFO").read_text(encoding="utf-8")
        self.assertIn("\tdepends = python-playwright", srcinfo)
        self.assertIn("\tpkgrel = 2", srcinfo)
        # Idempotent: daily syncs must not ratchet pkgrel.
        self.assertEqual(repairs.apply(self.folder), [])
        self.assertIn("pkgrel=2", (self.folder / "PKGBUILD").read_text(encoding="utf-8"))

    def test_versioned_upstream_adoption_satisfies_bare_repairs(self):
        # Blocker: upstream adopts python-setuptools>=68; the recorded
        # bare repair must be satisfied, not wedge every sync forever.
        (self.folder / "PKGBUILD").write_text(
            PKGBUILD + "makedepends=('python-setuptools>=68')\n"
            "depends=(python 'python-playwright>=1.40')\n", encoding="utf-8")
        (self.folder / ".SRCINFO").write_text(
            SRCINFO.replace("\tarch = x86_64\n",
                            "\tarch = x86_64\n\tmakedepends = python-setuptools>=68\n"
                            "\tdepends = python\n\tdepends = python-playwright>=1.40\n"),
            encoding="utf-8")
        repairs.record(self.folder, "makedepends", "python-setuptools")
        repairs.record(self.folder, "depends", "python-playwright")
        self.assertEqual(repairs.apply(self.folder), [])
        pkgbuild = (self.folder / "PKGBUILD").read_text(encoding="utf-8")
        self.assertIn("pkgrel=1", pkgbuild)  # adopted: no local bump
        self.assertEqual(pkgbuild.count("python-setuptools"), 1)

    def test_overlay_install_copies_and_updates_its_sha256sum_entry(self):
        upstream_install = "# upstream install\n"
        overlay_install = "# hardened local install\ngetent passwd\n"
        deb_sha, upstream_sha = "a" * 64, "b" * 64
        (self.folder / "PKGBUILD").write_text(
            "pkgname=tool-bin\n_pkgname=tool\npkgver=1.0\npkgrel=1\n"
            "arch=('x86_64')\ninstall=\"${pkgname}.install\"\n"
            "source=(\"${_pkgname}-${pkgver}.deb::https://example.invalid/tool.deb\"\n"
            "        \"${pkgname}.install\")\n"
            f"sha256sums=('{deb_sha}'\n            '{upstream_sha}')\n",
            encoding="utf-8")
        (self.folder / ".SRCINFO").write_text(
            "pkgbase = tool-bin\n\tpkgver = 1.0\n\tpkgrel = 1\n\tarch = x86_64\n"
            "\tsource = tool-1.0.deb::https://example.invalid/tool.deb\n"
            "\tsource = tool-bin.install\n"
            f"\tsha256sums = {deb_sha}\n\tsha256sums = {upstream_sha}\n\n"
            "pkgname = tool-bin\n", encoding="utf-8")
        (self.folder / "tool-bin.install").write_text(upstream_install, encoding="utf-8")
        overlay = self.folder / "overlay"
        overlay.mkdir()
        (overlay / "tool-bin.install").write_text(overlay_install, encoding="utf-8")
        repairs.record(self.folder, "overlay", "tool-bin.install")
        self.assertEqual(repairs.apply(self.folder),
                         ["overlay:tool-bin.install", "pkgrel:1->2"])
        self.assertEqual((self.folder / "tool-bin.install").read_text(encoding="utf-8"),
                         overlay_install)
        digest = hashlib.sha256(overlay_install.encode()).hexdigest()
        for name in ("PKGBUILD", ".SRCINFO"):
            text = (self.folder / name).read_text(encoding="utf-8")
            self.assertIn(digest, text, name)
            self.assertIn(deb_sha, text, name)  # upstream tarball sum untouched
            self.assertNotIn(upstream_sha, text, name)
        self.assertEqual(repairs.apply(self.folder), [])

    def test_overlay_must_not_replace_the_recipe_or_escape(self):
        for value in ("PKGBUILD", ".SRCINFO", "repairs.toml", "overlay/x.install"):
            with self.assertRaises(repairs.RepairError, msg=value):
                repairs.record(self.folder, "overlay", value)
        with self.assertRaises(repairs.RepairError):
            repairs.record(self.folder, "overlay", "../evil.install")

    def test_missing_overlay_file_is_an_error_not_a_noop(self):
        repairs.record(self.folder, "overlay", "tool-bin.install")
        with self.assertRaisesRegex(repairs.RepairError, "overlay.*missing"):
            repairs.apply(self.folder)

    def test_overlay_dir_is_excluded_from_the_fingerprint(self):
        base = {"PKGBUILD": b"pkgname=tool\n", "tool.install": b"upstream"}
        with_overlay = dict(base, **{"overlay/tool.install": b"ours",
                                     "overlay/sub/fix.patch": b"ours"})
        self.assertEqual(aur_snapshot.snapshot_fingerprint(base),
                         aur_snapshot.snapshot_fingerprint(with_overlay))
        self.assertIn("overlay", aur_snapshot.OWNED_FILES)


if __name__ == "__main__":
    unittest.main()
