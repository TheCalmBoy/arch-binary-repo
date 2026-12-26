"""Deterministic signing allowlist, downgrade guard, deletion propagation.

The publish integration tests run the real publish-repository.sh,
catalog_allowlist.py and validate-package.py against stubbed
gpg/repo-add/repo-remove/bsdtar/zstd/pacman, so they need no Arch
tooling and assert exactly what would (and would not) be signed.
"""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import catalog_allowlist as allowlist  # noqa: E402


def srcinfo(pkgbase, pkgver="1.0", pkgrel="1", arch="x86_64", extra="",
            pkgnames=None, epoch=None):
    lines = [f"pkgbase = {pkgbase}", f"\tpkgver = {pkgver}",
             f"\tpkgrel = {pkgrel}", f"\tarch = {arch}"]
    if epoch:
        lines.append(f"\tepoch = {epoch}")
    if extra:
        lines += [f"\t{line}" for line in extra.splitlines()]
    for name in pkgnames or [pkgbase]:
        lines += ["", f"pkgname = {name}"]
    return "\n".join(lines) + "\n"


def make_catalog(root, packages):
    for pkgbase, text in packages.items():
        folder = Path(root) / "packages" / pkgbase
        folder.mkdir(parents=True)
        (folder / ".SRCINFO").write_text(text, encoding="utf-8")
    return allowlist.load_catalog(root)


def record(pkgbase, pkgname, version, arch="x86_64", sha="a" * 64,
           relations=None, filename=None, directory="/incoming"):
    metadata = {"pkgbase": [pkgbase], "pkgname": [pkgname],
                "pkgver": [version], "arch": [arch]}
    for key, values in (relations or {}).items():
        metadata[key] = list(values)
    if filename is None:
        bare = version.split(":", 1)[-1]
        filename = f"{pkgname}-{bare}-{arch}.pkg.tar.zst"
    return allowlist.normalize_artifact(
        f"{directory}/{filename}", metadata, sha)


def status(*entries):
    return [{"name": name, "pkgbase": base, "version": version}
            for name, base, version in entries]


class ParserTests(unittest.TestCase):
    def test_epoch_split_and_arch_variants(self):
        parsed = allowlist.parse_srcinfo(srcinfo(
            "foo", pkgver="2.0", pkgrel="3", epoch="1",
            extra="provides = foo-virtual\nprovides_x86_64 = foo-x86\n"
                  "conflicts = foo-old\ninstall = foo.install",
            pkgnames=["foo", "foo-tools"]))
        spec = allowlist.spec_for(parsed, "foo-tools", arch="x86_64")
        self.assertEqual(spec["version"], "1:2.0-3")
        self.assertEqual(spec["relations"]["provides"],
                         ["foo-virtual", "foo-x86"])
        self.assertEqual(spec["install"], "foo.install")
        self.assertEqual(allowlist.expected_filename(spec, "x86_64"),
                         "foo-tools-2.0-3-x86_64.pkg.tar.zst")

    def test_malformed_srcinfo_fails_closed(self):
        for text in ("pkgname = foo\n",                      # no pkgbase
                     "pkgbase = foo\n",                      # no pkgname
                     "pkgbase = foo\nnot-a-pair\n\npkgname = foo\n",
                     srcinfo("foo", pkgver="1.0-1")):        # hyphen pkgver
            with self.subTest(text=text):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(ValueError):
                        make_catalog(tmp, {"foo": text})

    def test_duplicate_pkgname_and_unpublishable_arch_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "declared by both"):
                make_catalog(tmp, {"foo": srcinfo("foo", pkgnames=["shared"]),
                                   "bar": srcinfo("bar", pkgnames=["shared"])})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "neither x86_64 nor any"):
                make_catalog(tmp, {"foo": srcinfo("foo", arch="aarch64")})

    def test_real_catalog_loads_including_nyams(self):
        catalog = allowlist.load_catalog(ROOT)
        self.assertIn("nyams-bin", catalog["packages"])
        # Do not hardcode the version: autonomous upstream bumps would
        # break this test on every release. Assert a well-formed
        # [epoch:]pkgver-pkgrel instead.
        self.assertRegex(
            catalog["packages"]["nyams-bin"]["pkgnames"]["nyams-bin"]["version"],
            r"^(?:[0-9]+:)?[0-9][^-]*-[0-9]+$")


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.catalog = make_catalog(self.tmp.name, {
            "foo-bin": srcinfo("foo-bin", pkgver="2.0",
                               extra="provides = foo=2.0\nconflicts = foo\n"
                                     "replaces = foo-old"),
            "split": srcinfo("split", pkgnames=["split", "split-tools"]),
        })

    def plan(self, incoming=(), previous=(), entries=None):
        return allowlist.plan_publish(self.catalog, list(incoming),
                                      list(previous), entries)

    def codes(self, plan):
        return [error["code"] for error in plan["errors"]]

    def test_noop_when_catalog_and_published_agree(self):
        previous = [record("foo-bin", "foo-bin", "2.0-1",
                           directory="/repository")]
        plan = self.plan(previous=previous,
                         entries=status(("foo-bin", "foo-bin", "2.0-1")))
        # split is catalogued but unpublished: not publish's job to invent
        # it, and status already matches the signed state exactly.
        self.assertEqual(plan["decision"], "noop")
        self.assertEqual(plan["final_expected"],
                         [{"name": "foo-bin", "pkgbase": "foo-bin",
                           "version": "2.0-1"}])

    def test_true_noop(self):
        previous = [record("foo-bin", "foo-bin", "2.0-1",
                           directory="/repository"),
                    record("split", "split", "1.0-1", directory="/repository"),
                    record("split", "split-tools", "1.0-1",
                           directory="/repository")]
        plan = self.plan(previous=previous, entries=status(
            ("foo-bin", "foo-bin", "2.0-1"), ("split", "split", "1.0-1"),
            ("split-tools", "split", "1.0-1")))
        self.assertEqual(plan["decision"], "noop")
        self.assertEqual(plan["errors"], [])

    def test_extra_pkgbase_and_pkgname_rejected(self):
        plan = self.plan(incoming=[record("pacman", "pacman", "7.0-1")])
        self.assertEqual(plan["decision"], "reject")
        self.assertIn("extra_pkgbase", self.codes(plan))
        plan = self.plan(incoming=[record("foo-bin", "pacman", "2.0-1")])
        self.assertIn("extra_pkgname", self.codes(plan))

    def test_version_and_arch_must_match_srcinfo(self):
        plan = self.plan(incoming=[record("foo-bin", "foo-bin", "9.9-1")])
        self.assertIn("version_not_in_catalog", self.codes(plan))
        plan = self.plan(incoming=[record("foo-bin", "foo-bin", "2.0-1",
                                          arch="any")])
        self.assertIn("arch_not_in_catalog", self.codes(plan))

    def test_declared_relations_allowed_undeclared_rejected(self):
        ok = record("foo-bin", "foo-bin", "2.0-1", relations={
            "provides": ["foo=2.0", "libfoo.so=1-64"],  # soname is makepkg's
            "conflict": ["foo"], "replaces": ["foo-old"]})
        self.assertEqual(self.plan(incoming=[ok])["errors"], [])
        evil = record("foo-bin", "foo-bin", "2.0-1",
                      relations={"replaces": ["pacman"],
                                 "provides": ["pacman=7.0"]})
        plan = self.plan(incoming=[evil])
        self.assertEqual(plan["decision"], "reject")
        self.assertIn("undeclared_relations", self.codes(plan))
        self.assertIn("pacman", json.dumps(plan["errors"]))

    def test_incomplete_split_and_duplicates_rejected(self):
        plan = self.plan(incoming=[record("split", "split", "1.0-1")])
        self.assertIn("incomplete_split_package", self.codes(plan))
        both = [record("split", "split", "1.0-1"),
                record("split", "split-tools", "1.0-1")]
        self.assertEqual(self.plan(incoming=both)["errors"], [])
        plan = self.plan(incoming=both + both[:1])
        self.assertIn("duplicate_pkgname", self.codes(plan))

    def test_downgrade_rejected(self):
        previous = [record("foo-bin", "foo-bin", "2.0-2",
                           directory="/repository")]
        # catalog says 2.0-1, published is 2.0-2: git itself downgraded
        plan = self.plan(incoming=[record("foo-bin", "foo-bin", "2.0-1")],
                         previous=previous)
        self.assertIn("downgrade", self.codes(plan))
        self.assertIn("pkgrel", plan["fix_hints"][0] + json.dumps(plan))

    def test_same_version_different_content_requires_pkgrel_bump(self):
        previous = [record("foo-bin", "foo-bin", "2.0-1", sha="b" * 64,
                           directory="/repository")]
        plan = self.plan(
            incoming=[record("foo-bin", "foo-bin", "2.0-1", sha="c" * 64)],
            previous=previous)
        # Same-version rebuild is dropped with a warning, never clobbered
        # and never blocks unrelated publishes.
        self.assertEqual(plan["errors"], [])
        self.assertIn("same_version_different_content",
                      {w["code"] for w in plan["warnings"]})
        self.assertEqual(plan["incoming"], [])
        identical = self.plan(
            incoming=[record("foo-bin", "foo-bin", "2.0-1", sha="b" * 64)],
            previous=previous)
        self.assertEqual(identical["errors"], [])
        self.assertEqual(identical["incoming"], [])

    def test_upgrade_allowed(self):
        previous = [record("foo-bin", "foo-bin", "1.9-9", sha="b" * 64,
                           directory="/repository")]
        plan = self.plan(incoming=[record("foo-bin", "foo-bin", "2.0-1")],
                         previous=previous)
        self.assertEqual(plan["decision"], "publish")
        self.assertEqual(plan["errors"], [])

    def test_previous_arch_collision_keeps_catalog_arch_file(self):
        # any + x86_64 at the same version are different identities.
        # Pkgname-only dedup kept whichever path sorted first (any) and
        # pruned the catalog-correct x86_64 file.
        for previous in (
                [record("foo-bin", "foo-bin", "2.0-1", arch="any",
                        directory="/repository"),
                 record("foo-bin", "foo-bin", "2.0-1", arch="x86_64",
                        directory="/repository")],
                [record("foo-bin", "foo-bin", "2.0-1", arch="x86_64",
                        directory="/repository"),
                 record("foo-bin", "foo-bin", "2.0-1", arch="any",
                        directory="/repository")]):
            with self.subTest(order=[item["arch"] for item in previous]):
                plan = self.plan(
                    previous=previous,
                    entries=status(("foo-bin", "foo-bin", "2.0-1")))
                self.assertEqual(plan["errors"], [])
                self.assertEqual(
                    plan["deletions"]["delete_files"],
                    ["/repository/foo-bin-2.0-1-any.pkg.tar.zst"])
                self.assertEqual(plan["deletions"]["remove_names"], [])
                self.assertIn("stale_arch_pruned",
                              {w["code"] for w in plan["warnings"]})
                self.assertEqual(plan["final_expected"],
                                 [{"name": "foo-bin", "pkgbase": "foo-bin",
                                   "version": "2.0-1"}])
                self.assertEqual(plan["decision"], "publish")

    def test_previous_duplicate_same_identity_prunes_older(self):
        previous = [record("foo-bin", "foo-bin", "1.9-1",
                           directory="/repository"),
                    record("foo-bin", "foo-bin", "2.0-1",
                           directory="/repository")]
        plan = self.plan(previous=previous,
                         entries=status(("foo-bin", "foo-bin", "2.0-1")))
        self.assertEqual(plan["deletions"]["delete_files"],
                         ["/repository/foo-bin-1.9-1-x86_64.pkg.tar.zst"])
        self.assertIn("duplicate_previous",
                      {w["code"] for w in plan["warnings"]})

    def test_sole_stale_arch_previous_kept_until_replacement(self):
        # Catalog moved foo-bin to x86_64 but only the any file is
        # published and nothing was rebuilt: keep the sole copy rather
        # than deleting the package out of the repository.
        previous = [record("foo-bin", "foo-bin", "2.0-1", arch="any",
                           directory="/repository")]
        plan = self.plan(previous=previous,
                         entries=status(("foo-bin", "foo-bin", "2.0-1")))
        self.assertEqual(plan["deletions"]["delete_files"], [])
        self.assertEqual(plan["decision"], "noop")

    def test_arch_change_same_version_not_dropped_prunes_old_arch(self):
        previous = [record("foo-bin", "foo-bin", "2.0-1", arch="any",
                           directory="/repository")]
        plan = self.plan(
            incoming=[record("foo-bin", "foo-bin", "2.0-1", arch="x86_64")],
            previous=previous,
            entries=status(("foo-bin", "foo-bin", "2.0-1")))
        self.assertEqual(plan["errors"], [])
        self.assertEqual(len(plan["incoming"]), 1)
        self.assertEqual(plan["deletions"]["delete_files"],
                         ["/repository/foo-bin-2.0-1-any.pkg.tar.zst"])
        self.assertEqual(plan["deletions"]["remove_names"], [])
        self.assertIn("arch_change_same_version",
                      {w["code"] for w in plan["warnings"]})
        self.assertEqual(plan["decision"], "publish")

    def test_downgrade_across_arch_rejected(self):
        # Switching arch must not smuggle a downgrade past the guard:
        # the published any file is newer than the incoming x86_64 one.
        previous = [record("foo-bin", "foo-bin", "2.0-2", arch="any",
                           directory="/repository")]
        plan = self.plan(
            incoming=[record("foo-bin", "foo-bin", "2.0-1", arch="x86_64")],
            previous=previous)
        self.assertIn("downgrade", self.codes(plan))

    def test_incoming_same_pkgname_different_arch_not_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog = make_catalog(tmp, {
                "foo-bin": srcinfo("foo-bin", pkgver="2.0", arch="x86_64",
                                   extra="arch = any")})
            plan = allowlist.plan_publish(catalog, [
                record("foo-bin", "foo-bin", "2.0-1", arch="any"),
                record("foo-bin", "foo-bin", "2.0-1", arch="x86_64"),
            ], [], [])
            self.assertEqual(plan["errors"], [])
            self.assertEqual(len(plan["incoming"]), 2)

    def test_pkgbase_rename_same_version_not_dropped(self):
        # Published under the old pkgbase, catalog now binds foo-bin to
        # pkgbase foo-bin: a same-version artifact is the rename
        # propagating, not an unchanged rebuild to drop.
        previous = [record("foo", "foo-bin", "2.0-1", sha="b" * 64,
                           directory="/repository")]
        plan = self.plan(
            incoming=[record("foo-bin", "foo-bin", "2.0-1", sha="c" * 64)],
            previous=previous,
            entries=status(("foo-bin", "foo", "2.0-1")))
        self.assertEqual(plan["errors"], [])
        self.assertEqual(len(plan["incoming"]), 1)
        self.assertIn("pkgbase_rename_same_version",
                      {w["code"] for w in plan["warnings"]})
        self.assertNotIn("same_version_different_content",
                         {w["code"] for w in plan["warnings"]})
        self.assertEqual(plan["final_expected"],
                         [{"name": "foo-bin", "pkgbase": "foo-bin",
                           "version": "2.0-1"}])
        self.assertEqual(plan["decision"], "publish")

    def test_pkgbase_rename_propagates_to_final_expected(self):
        # No rebuild: the expected final pkgbase still comes from the
        # catalog, so status (still carrying the old pkgbase) is
        # refreshed instead of the rename looking already-propagated.
        previous = [record("foo", "foo-bin", "2.0-1",
                           directory="/repository")]
        plan = self.plan(previous=previous,
                         entries=status(("foo-bin", "foo", "2.0-1")))
        self.assertEqual(plan["final_expected"],
                         [{"name": "foo-bin", "pkgbase": "foo-bin",
                           "version": "2.0-1"}])
        self.assertTrue(plan["status_refresh"])
        self.assertEqual(plan["decision"], "publish")
        self.assertIn("status_pkgbase_mismatch",
                      {w["code"] for w in plan["warnings"]})

    def test_pkgbase_rename_and_arch_change_same_version(self):
        previous = [record("foo", "foo-bin", "2.0-1", arch="any",
                           directory="/repository")]
        plan = self.plan(
            incoming=[record("foo-bin", "foo-bin", "2.0-1", arch="x86_64")],
            previous=previous,
            entries=status(("foo-bin", "foo", "2.0-1")))
        self.assertEqual(plan["errors"], [])
        self.assertEqual(len(plan["incoming"]), 1)
        self.assertEqual(plan["deletions"]["delete_files"],
                         ["/repository/foo-bin-2.0-1-any.pkg.tar.zst"])
        self.assertEqual(plan["final_expected"],
                         [{"name": "foo-bin", "pkgbase": "foo-bin",
                           "version": "2.0-1"}])

    def test_deletion_both_arches_remove_name_once(self):
        previous = [record("gone-bin", "gone-bin", "1.0-1", arch="any",
                           directory="/repository"),
                    record("gone-bin", "gone-bin", "1.0-1", arch="x86_64",
                           directory="/repository")]
        plan = self.plan(previous=previous)
        self.assertEqual(plan["deletions"]["remove_names"], ["gone-bin"])
        self.assertEqual(len(plan["deletions"]["delete_files"]), 2)

    def test_deletion_propagates_with_no_new_packages(self):
        # Kept split members make this a normal (non-mass) deletion:
        # 2 of 5 published names, under the mass-deletion guard.
        previous = [record("foo-bin", "foo-bin", "2.0-1",
                           directory="/repository"),
                    record("gone-bin", "gone-bin", "1.0-1",
                           directory="/repository"),
                    record("split", "split", "1.0-1",
                           directory="/repository"),
                    record("split", "split-tools", "1.0-1",
                           directory="/repository"),
                    record("split", "split-oldmember", "1.0-1",
                           directory="/repository")]
        plan = self.plan(previous=previous, entries=status(
            ("foo-bin", "foo-bin", "2.0-1"), ("gone-bin", "gone-bin", "1.0-1"),
            ("split", "split", "1.0-1"),
            ("split-tools", "split", "1.0-1"),
            ("split-oldmember", "split", "1.0-1")))
        self.assertEqual(plan["decision"], "publish")
        self.assertEqual(plan["deletions"]["remove_names"],
                         ["gone-bin", "split-oldmember"])
        self.assertEqual(len(plan["deletions"]["delete_files"]), 2)

    def test_replaces_never_removes_a_catalog_package(self):
        previous = [record("split", "split", "1.0-1", directory="/repository"),
                    record("split", "split-tools", "1.0-1",
                           directory="/repository")]
        incoming = [record("foo-bin", "foo-bin", "2.0-1",
                           relations={"replaces": ["foo-old"]})]
        plan = self.plan(incoming=incoming, previous=previous)
        self.assertEqual(plan["deletions"]["remove_names"], [])

    def test_status_refresh_and_evidence_bundle(self):
        previous = [record("foo-bin", "foo-bin", "2.0-1",
                           directory="/repository")]
        plan = self.plan(previous=previous, entries=status(
            ("foo-bin", "foo-bin", "2.0-1"), ("zombie", "zombie", "1.0-1")))
        self.assertEqual(plan["decision"], "publish")  # regenerate status
        bundle = allowlist.evidence_text(plan)
        self.assertIn("EVIDENCE_BUNDLE_BEGIN", bundle)
        parsed = json.loads("\n".join(bundle.splitlines()[1:-1]))
        self.assertEqual(parsed["schema"], allowlist.EVIDENCE_SCHEMA)
        self.assertIn("foo-bin", parsed["catalog"])
        self.assertTrue(parsed["previous"][0]["sha256"])

    def test_deletion_pending_for_matrix_sentinel(self):
        stale = allowlist.deletion_pending(
            status(("foo-bin", "foo-bin", "2.0-1"),
                   ("gone", "gone", "1.0-1")), self.catalog)
        self.assertEqual([item["name"] for item in stale], ["gone"])
        # A pkgbase rename is also pending work for the sentinel: the
        # pkgname is still catalogued, but under a different pkgbase
        # than status carries, so a publish run must propagate it.
        stale = allowlist.deletion_pending(
            status(("foo-bin", "foo", "2.0-1")), self.catalog)
        self.assertEqual([item["name"] for item in stale], ["foo-bin"])


class MatrixSentinelTests(unittest.TestCase):
    def test_should_build_sentinel_skips_and_unknown_fails_closed(self):
        for pkgbase, expected in ((allowlist.SENTINEL_PKGBASE, 1),
                                  ("definitely-not-catalogued", 2)):
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "should-build.py"), pkgbase,
                 "https://example.invalid", "false"],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_build_matrix_emits_sentinel_for_deletion_only(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "build_matrix", SCRIPTS / "build-matrix.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            catalog = make_catalog(tmp, {"foo-bin": srcinfo("foo-bin")})
            sentinel, stale = module.deletion_sentinel(
                status(("gone", "gone", "1.0-1")),
                [{"pkgbase": "foo-bin"}], catalog)
            self.assertEqual(sentinel["pkgbase"], allowlist.SENTINEL_PKGBASE)
            self.assertEqual(stale[0]["name"], "gone")
            sentinel, stale = module.deletion_sentinel(
                status(("foo-bin", "foo-bin", "1.0-1")),
                [{"pkgbase": "foo-bin"}], catalog)
            self.assertIsNone(sentinel)
            self.assertEqual(stale, [])


class GuardTests(unittest.TestCase):
    """Empty/mass deletion, malformed state, NAME hardening (F4)."""

    def catalog(self, tmp, packages=("foo-bin",)):
        return make_catalog(tmp, {name: srcinfo(name) for name in packages})

    def test_name_rejects_leading_dash_dotdot_uppercase(self):
        for bad in ("-foo", "--check-dependencies", "..", ".foo", "FOO",
                    "foo..bar", ""):
            self.assertIsNone(allowlist.NAME.fullmatch(bad), bad)
        for good in ("foo", "foo-bin", "libsigc++", "python3.11", "a"):
            self.assertIsNotNone(allowlist.NAME.fullmatch(good), good)
        with self.assertRaises(ValueError):
            allowlist.parse_srcinfo(srcinfo("-foo"))
        with self.assertRaises(ValueError):
            record("foo-bin", "foo-bin", "x:1-1")
        with self.assertRaises(ValueError):
            record("foo-bin", "foo-bin", "1.0")

    def test_duplicate_scalar_and_epoch_zero_srcinfo(self):
        with self.assertRaisesRegex(ValueError, "duplicate pkgver"):
            allowlist.parse_srcinfo(
                "pkgbase = foo\n\tpkgver = 1\n\tpkgver = 2\n"
                "\tpkgrel = 1\n\tarch = x86_64\n\npkgname = foo\n")
        parsed = allowlist.parse_srcinfo(srcinfo("foo", epoch="0"))
        self.assertEqual(allowlist.spec_for(parsed, "foo")["version"], "1.0-1")

    def test_package_folder_replaced_by_file_is_error_not_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.catalog(tmp)
            (Path(tmp) / "packages" / ".gitkeep").write_text("")
            allowlist.load_catalog(tmp)  # allowlisted file is fine
            (Path(tmp) / "packages" / "bar-bin").write_text("oops")
            with self.assertRaisesRegex(ValueError, "not a package directory"):
                allowlist.load_catalog(tmp)

    def test_empty_catalog_refuses_to_wipe_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "packages").mkdir()
            catalog = allowlist.load_catalog(tmp)
            previous = [record("foo-bin", "foo-bin", "1.0-1",
                               directory="/repository")]
            plan = allowlist.plan_publish(catalog, [], previous, [])
            self.assertEqual(plan["decision"], "reject")
            self.assertIn("empty_catalog",
                          [e["code"] for e in plan["errors"]])
            allowed = allowlist.plan_publish(
                catalog, [], previous, [],
                allow_mass_deletion={"foo-bin"})
            self.assertEqual(allowed["decision"], "publish")
            self.assertEqual(allowed["deletions"]["remove_names"], ["foo-bin"])

    def test_mass_deletion_guard_and_single_deletion_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog = self.catalog(tmp)
            previous = [record(name, name, "1.0-1", directory="/repository")
                        for name in ("foo-bin", "gone-a", "gone-b")]
            plan = allowlist.plan_publish(catalog, [], previous, [])
            self.assertEqual(plan["decision"], "reject")  # 2 of 3
            self.assertIn("mass_deletion",
                          [e["code"] for e in plan["errors"]])
            allowed = allowlist.plan_publish(
                catalog, [], previous, [], allow_mass_deletion=True)
            self.assertEqual(allowed["decision"], "publish")
            # Token naming only one of the two does not allow it.
            partial = allowlist.plan_publish(
                catalog, [], previous, [],
                allow_mass_deletion={"gone-a"})
            self.assertEqual(partial["decision"], "reject")
            single = allowlist.plan_publish(catalog, [], previous[:2], [])
            self.assertEqual(single["decision"], "publish")
            self.assertEqual(single["deletions"]["remove_names"], ["gone-a"])

    def test_first_publish_incoming_without_previous_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog = self.catalog(tmp)
            plan = allowlist.plan_publish(
                catalog, [record("foo-bin", "foo-bin", "1.0-1")], [], None)
            self.assertEqual(plan["decision"], "publish")
            self.assertEqual(plan["errors"], [])

    def test_malformed_status_is_structured_reject_not_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog = self.catalog(tmp)
            for entries in (["oops"], "oops", 3,
                            [{"name": "foo-bin", "pkgbase": "foo-bin",
                              "version": "x:1-1"}],
                            [{"name": 3, "pkgbase": "foo-bin",
                              "version": "1.0-1"}],
                            [{"name": "foo-bin", "pkgbase": "foo-bin",
                              "version": "1.0-1"},
                             {"name": "foo-bin", "pkgbase": "foo-bin",
                              "version": "1.0-1"}]):
                plan = allowlist.plan_publish(catalog, [], [], entries)
                self.assertEqual(plan["decision"], "reject", entries)
                self.assertIn("malformed_status",
                              [e["code"] for e in plan["errors"]])
                json.dumps(plan)  # evidence bundle serializes
            self.assertEqual(
                allowlist.deletion_pending(["oops"], catalog),
                [{"name": None, "pkgbase": None, "version": None}])

    def test_plan_from_disk_missing_state_fails_closed_with_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.catalog(tmp)
            root = Path(tmp)
            plan = allowlist.plan_from_disk(
                root, root / "incoming", root / "repository",
                root / "status.json")
            self.assertEqual(plan["decision"], "reject")
            self.assertTrue(any("missing" in e["message"]
                                for e in plan["errors"]))
            json.dumps(plan)
            # Explicit first publish: absent state is expected.
            plan = allowlist.plan_from_disk(
                root, root / "incoming", root / "repository",
                root / "status.json", first_publish=True)
            self.assertNotEqual(plan["decision"], "reject")
            # Dirs present but status missing still fails closed.
            (root / "incoming").mkdir()
            (root / "repository").mkdir()
            plan = allowlist.plan_from_disk(
                root, root / "incoming", root / "repository",
                root / "status.json")
            self.assertEqual(plan["decision"], "reject")

    def test_mass_deletion_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.catalog(tmp)
            root = Path(tmp)
            (root / "incoming").mkdir()
            (root / "repository").mkdir()
            (root / "repository" / "myrepo.db.tar.zst").write_bytes(b"db")
            (root / "status.json").write_text(json.dumps({"packages": status(
                ("gone-a", "gone-a", "1.0-1"),
                ("gone-b", "gone-b", "1.0-1"))}))
            plan = allowlist.plan_from_disk(
                root, root / "incoming", root / "repository",
                root / "status.json")
            self.assertEqual(plan["decision"], "reject")
            (root / "packages" / ".allow-mass-deletion").write_text(
                "gone-a\ngone-b\n")
            plan = allowlist.plan_from_disk(
                root, root / "incoming", root / "repository",
                root / "status.json")
            self.assertNotEqual(plan["decision"], "reject", plan["errors"])

    def test_cli_malformed_status_emits_evidence_no_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.catalog(tmp)
            root = Path(tmp)
            (root / "incoming").mkdir()
            (root / "repository").mkdir()
            (root / "repository" / "myrepo.db.tar.zst").write_bytes(b"db")
            (root / "status.json").write_text('["not-a-dict"]')
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "catalog_allowlist.py"),
                 "plan", "--root", tmp,
                 "--incoming-dir", str(root / "incoming"),
                 "--repo-dir", str(root / "repository"),
                 "--status", str(root / "status.json")],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 3)
            self.assertIn("EVIDENCE_BUNDLE_BEGIN", result.stdout)
            self.assertIn("gather_error", result.stdout)
            self.assertNotIn("Traceback", result.stdout + result.stderr)


def load_script(name):
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_").removesuffix(".py"), SCRIPTS / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RestorePreviousTests(unittest.TestCase):
    FP = "A" * 40

    def setUp(self):
        self.restore = load_script("restore-previous.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dest = Path(self.tmp.name) / "repository"
        self.assets = {
            "myrepo.db.tar.zst": b"db",
            "myrepo.db.tar.zst.sig": b"sig",
            "myrepo.files": b"filesdb",
            "myrepo.files.sig": b"filessig",
            "foo-1.0-1-x86_64.pkg.tar.zst": b"pkg",
            "foo-1.0-1-x86_64.pkg.tar.zst.sig": b"pkgsig",
            "status.json": b'{"packages": []}',
        }

    def fake_get(self, url):
        name = url.rsplit("/", 1)[-1]
        if name not in self.assets:
            raise urllib.error.HTTPError(url, 404, "not found", None, None)
        return io.BytesIO(self.assets[name])

    def fake_run(self, argv, **kwargs):
        if argv[0] == "gpg":
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"[GNUPG:] VALIDSIG {self.FP} 2026\n")
        return subprocess.CompletedProcess(
            argv, 0,
            stdout="%FILENAME%\nfoo-1.0-1-x86_64.pkg.tar.zst\n")

    def run_restore(self, env=None):
        env = {"REPO_GPG_FINGERPRINT": self.FP, **(env or {})}
        with mock.patch.object(self.restore, "get", self.fake_get), \
                mock.patch.object(self.restore.subprocess, "run",
                                  self.fake_run):
            return self.restore.main(
                ["https://example.invalid/repo", "myrepo", str(self.dest)],
                env=env)

    def test_restores_db_and_files_db_with_pinned_key(self):
        self.assertEqual(self.run_restore(), 0)
        for name in ("myrepo.db.tar.zst", "myrepo.db", "myrepo.files",
                     "myrepo.files.sig", "myrepo.files.tar.zst",
                     "myrepo.files.tar.zst.sig",
                     "foo-1.0-1-x86_64.pkg.tar.zst"):
            self.assertTrue((self.dest / name).is_file(), name)
        self.assertEqual((self.dest / "myrepo.files.tar.zst").read_bytes(),
                         b"filesdb")
        self.assertTrue((Path(self.tmp.name) / "status.json").is_file())

    def test_wrong_signing_key_refused(self):
        self.FP = "B" * 40
        with self.assertRaisesRegex(SystemExit, "pinned repo key"):
            self.run_restore(env={"REPO_GPG_FINGERPRINT": "A" * 40})

    def test_double_404_needs_explicit_first_publish(self):
        self.assets = {}
        with self.assertRaisesRegex(SystemExit, "first publish"):
            self.run_restore()
        stale = Path(self.tmp.name) / "status.json"
        stale.write_text("{}")
        self.assertEqual(
            self.run_restore(env={"ARCH_REPO_ALLOW_FIRST_PUBLISH": "1"}), 0)
        self.assertFalse(stale.exists())

    def test_filename_collisions_rejected(self):
        validate = self.restore.validate_filenames
        for names in (["foo-1.0-1-x86_64.pkg.tar.zst"] * 2,
                      ["myrepo.db.tar.zst"],
                      ["myrepo.files"],
                      ["status.json"],
                      ["foo-1.0-1-x86_64.pkg.tar.zst.sig"],
                      ["../foo-1.0-1-x86_64.pkg.tar.zst"],
                      ["-foo-1.0-1-x86_64.pkg.tar.zst"]):
            with self.assertRaises(SystemExit, msg=str(names)):
                validate(names, "myrepo")


class VerifyPublishedTests(unittest.TestCase):
    def setUp(self):
        self.verify = load_script("verify-published.py")
        self.urls = []
        self.status = {"packages": [{"name": "foo", "pkgbase": "foo",
                                     "version": "2.0-1"}]}

    def fake_urlopen(self, request, timeout=None):
        url = request.full_url
        self.urls.append(url)
        if "status.json" in url:
            return io.BytesIO(json.dumps(self.status).encode())
        if url.split("?")[0].endswith((".db.tar.zst", ".db.tar.zst.sig")):
            return io.BytesIO(b"signed-db")
        raise urllib.error.HTTPError(url, 404, "not found", None, None)

    def run_verify(self, argv):
        with mock.patch.object(self.verify.urllib.request, "urlopen",
                               self.fake_urlopen), \
                mock.patch.object(self.verify.shutil, "which",
                                  return_value=None):
            return self.verify.main(argv)

    def test_expect_version_and_cache_bust_and_signed_db(self):
        self.assertEqual(
            self.run_verify(["foo", "--expect-version", "2.0-1"]), 0)
        self.assertTrue(all("?verify=" in url for url in self.urls))
        self.assertTrue(any("myrepo.db.tar.zst.sig" in url
                            for url in self.urls))
        self.assertEqual(
            self.run_verify(["foo", "--expect-version", "3.0-1"]), 1)
        self.assertEqual(self.run_verify(["absent"]), 1)

    def test_malformed_status_is_exit_2(self):
        self.status = "oops"
        self.assertEqual(self.run_verify(["foo"]), 2)
        with self.assertRaises(ValueError):
            self.verify.find_package({"packages": "oops"}, "foo")
        self.assertEqual(self.run_verify([]), 2)


# --- publish integration ---------------------------------------------------

STUBS = {
    "python": "#!/bin/sh\nexec python3 \"$@\"\n",
    "pacman": "#!/bin/sh\nexit 0\n",
    "zstd": """#!/bin/sh
if [ "$1" = "-dc" ]; then cat "$2"; fi
exit 0
""",
    "gpg": """#!/bin/sh
echo "gpg $*" >> "$STUB_LOG"
case " $* " in
  *" --import "*) cat >/dev/null ;;
  *" --detach-sign "*) for last; do :; done; echo fake-sig > "$last.sig" ;;
  *" --export "*) echo "FAKE PUBLIC KEY" ;;
esac
exit 0
""",
    "repo-add": """#!/bin/sh
echo "repo-add $*" >> "$STUB_LOG"
for arg in "$@"; do case "$arg" in *.db.tar.zst) db="$arg";; esac; done
touch "$db" "$db.sig"
dir=$(dirname "$db"); base=$(basename "$db" .db.tar.zst)
touch "$dir/$base.db" "$dir/$base.db.sig" "$dir/$base.files" "$dir/$base.files.sig"
exit 0
""",
    "repo-remove": """#!/bin/sh
echo "repo-remove $*" >> "$STUB_LOG"
for arg in "$@"; do case "$arg" in *.db.tar.zst) db="$arg";; esac; done
touch "$db" "$db.sig"
dir=$(dirname "$db"); base=$(basename "$db" .db.tar.zst)
touch "$dir/$base.db" "$dir/$base.db.sig" "$dir/$base.files" "$dir/$base.files.sig"
exit 0
""",
    "bsdtar": """#!/usr/bin/env python3
import sys, tarfile
mode, path = sys.argv[1], sys.argv[2]
with tarfile.open(path) as archive:
    if mode == "-xOf":
        sys.stdout.write(archive.extractfile(sys.argv[3]).read().decode())
    elif mode == "-tf":
        print("\\n".join(m.name for m in archive.getmembers()))
    elif mode == "-tvf":
        for m in archive.getmembers():
            if m.issym():
                print(f"lrwxrwxrwx 0 0 0 0 Jan  1 00:00 {m.name} -> {m.linkname}")
            else:
                print(f"-rw-r--r-- 0 0 0 {m.size} Jan  1 00:00 {m.name}")
""",
}

RESTORE_STUB = '"""Previous state is pre-placed by the test."""\n'
DASHBOARD_STUB = '''
import json, sys
from pathlib import Path
repo = Path(sys.argv[1])
entries = []
for package in sorted(repo.glob("*.pkg.tar.zst")):
    name, pkgver, pkgrel, arch = package.name[:-len(".pkg.tar.zst")].rsplit("-", 3)
    entries.append({"name": name, "pkgbase": name,
                    "version": f"{pkgver}-{pkgrel}", "arch": arch})
(repo.parent / "status.json").write_text(json.dumps({"packages": entries}))
(repo.parent / "index.html").write_text("<html>stub</html>")
'''


def make_package(path, pkgbase, pkgname, version, arch="x86_64",
                 relations=None, marker=b"payload", mode=0o755,
                 extra_members=()):
    info = [f"pkgname = {pkgname}", f"pkgbase = {pkgbase}",
            f"pkgver = {version}", "pkgdesc = test", f"arch = {arch}",
            "license = MIT"]
    for key, values in (relations or {}).items():
        info += [f"{key} = {value}" for value in values]
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w") as archive:
        for name, data, member_mode in (
                [(".PKGINFO", ("\n".join(info) + "\n").encode(), 0o644),
                 (".MTREE", b"", 0o644),
                 (f"usr/bin/{pkgname}", marker, mode)]
                + list(extra_members)):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = member_mode
            archive.addfile(member, io.BytesIO(data))
    return path


class PublishIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name) / "workspace"
        (self.ws / "scripts").mkdir(parents=True)
        for name in ("publish-repository.sh", "validate-package.py",
                     "catalog_allowlist.py", "release_retention.py"):
            shutil.copy(SCRIPTS / name, self.ws / "scripts" / name)
        (self.ws / "scripts" / "restore-previous.py").write_text(RESTORE_STUB)
        (self.ws / "scripts" / "generate-dashboard.py").write_text(DASHBOARD_STUB)
        stubbin = Path(self.tmp.name) / "stubbin"
        stubbin.mkdir()
        for name, body in STUBS.items():
            stub = stubbin / name
            stub.write_text(body)
            stub.chmod(0o755)
        self.stubbin = stubbin
        self.log = Path(self.tmp.name) / "stub.log"
        self.log.write_text("")
        (self.ws / "incoming").mkdir()
        (self.ws / "repository").mkdir()
        (self.ws / "repository" / "myrepo.db.tar.zst").write_bytes(b"db")
        self.catalog_package("foo-bin", "2.0", "1")

    def catalog_package(self, pkgbase, pkgver, pkgrel, extra=""):
        folder = self.ws / "packages" / pkgbase
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ".SRCINFO").write_text(
            srcinfo(pkgbase, pkgver=pkgver, pkgrel=pkgrel, extra=extra))

    def previous(self, pkgbase, version, marker=b"old"):
        path = make_package(
            self.ws / "repository" / f"{pkgbase}-{version}-x86_64.pkg.tar.zst",
            pkgbase, pkgbase, version, marker=marker)
        Path(f"{path}.sig").write_text("sig")
        return path

    def incoming(self, pkgbase, version, **kwargs):
        return make_package(
            self.ws / "incoming" / f"{pkgbase}-{version}-x86_64.pkg.tar.zst",
            pkgbase, pkgbase, version, **kwargs)

    def write_status(self, *entries):
        (self.ws / "status.json").write_text(json.dumps(
            {"packages": status(*entries)}))

    def run_publish(self):
        env = {**os.environ,
               "GITHUB_WORKSPACE": str(self.ws),
               "GITHUB_OUTPUT": str(self.ws / "github-output.txt"),
               "REPO_BASE_URL": "https://example.invalid/repo",
               "REPO_NAME": "myrepo",
               "REPO_GPG_PRIVATE_KEY": "fake-private-key",
               "REPO_GPG_KEY_ID": "FAKEKEY",
               "STUB_LOG": str(self.log),
               "PATH": f"{self.stubbin}:{os.environ['PATH']}"}
        return subprocess.run(
            ["bash", str(self.ws / "scripts" / "publish-repository.sh")],
            capture_output=True, text=True, env=env, cwd=self.ws, timeout=120)

    def output(self):
        path = self.ws / "github-output.txt"
        return path.read_text() if path.is_file() else ""

    def stub_calls(self):
        return self.log.read_text()

    def test_deletion_only_publish_repo_removes_zombie(self):
        self.previous("foo-bin", "2.0-1")
        zombie = self.previous("gone-bin", "1.0-1")
        self.write_status(("foo-bin", "foo-bin", "2.0-1"),
                          ("gone-bin", "gone-bin", "1.0-1"))
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("published=true", self.output())
        self.assertIn("repo-remove", self.stub_calls())
        self.assertIn("gone-bin", self.stub_calls())
        self.assertFalse(zombie.exists())
        self.assertTrue((self.ws / "repository"
                         / "foo-bin-2.0-1-x86_64.pkg.tar.zst").exists())
        evidence = json.loads((self.ws / "publish-evidence.json").read_text())
        self.assertEqual(evidence["deletions"]["remove_names"], ["gone-bin"])
        published_status = json.loads(
            (self.ws / "site" / "status.json").read_text())
        self.assertEqual([item["name"] for item in published_status["packages"]],
                         ["foo-bin"])

    def test_unchanged_catalog_is_noop(self):
        self.previous("foo-bin", "2.0-1")
        self.write_status(("foo-bin", "foo-bin", "2.0-1"))
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("published=false", self.output())
        self.assertNotIn("repo-remove", self.stub_calls())
        self.assertNotIn("repo-add", self.stub_calls())
        self.assertNotIn("--detach-sign", self.stub_calls())

    def test_downgrade_rejected_before_signing_or_removing(self):
        self.previous("foo-bin", "2.0-2")
        self.incoming("foo-bin", "2.0-1", marker=b"newer-content")
        self.write_status(("foo-bin", "foo-bin", "2.0-2"))
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("downgrade", result.stdout + result.stderr)
        self.assertIn("EVIDENCE_BUNDLE_BEGIN", result.stdout)
        self.assertNotIn("--detach-sign", self.stub_calls())
        self.assertNotIn("repo-add", self.stub_calls())
        self.assertNotIn("repo-remove", self.stub_calls())

    def test_same_version_different_content_kept_not_clobbered(self):
        self.previous("foo-bin", "2.0-1", marker=b"published")
        self.incoming("foo-bin", "2.0-1", marker=b"rewritten")
        self.write_status(("foo-bin", "foo-bin", "2.0-1"))
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("same_version_different_content",
                      result.stdout + result.stderr)
        self.assertIn("bump pkgrel", result.stdout + result.stderr)
        self.assertNotIn("--detach-sign", self.stub_calls())

    def test_extra_artifact_replacing_pacman_never_signed(self):
        self.previous("foo-bin", "2.0-1")
        make_package(self.ws / "incoming" / "pacman-7.0-1-x86_64.pkg.tar.zst",
                     "pacman", "pacman", "7.0-1",
                     relations={"replaces": ["pacman"]})
        self.write_status(("foo-bin", "foo-bin", "2.0-1"))
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("extra_pkgbase", result.stdout + result.stderr)
        self.assertNotIn("--detach-sign", self.stub_calls())
        self.assertNotIn("repo-remove", self.stub_calls())

    def test_undeclared_replaces_in_catalog_package_rejected(self):
        self.previous("foo-bin", "1.0-1")
        self.incoming("foo-bin", "2.0-1",
                      relations={"replaces": ["pacman"]})
        self.write_status(("foo-bin", "foo-bin", "1.0-1"))
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("undeclared_relations", result.stdout + result.stderr)
        self.assertNotIn("--detach-sign", self.stub_calls())

    def test_upgrade_publishes_and_signs(self):
        self.previous("foo-bin", "1.0-1")
        self.incoming("foo-bin", "2.0-1", marker=b"new")
        self.write_status(("foo-bin", "foo-bin", "1.0-1"))
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("published=true", self.output())
        self.assertIn("--detach-sign", self.stub_calls())
        self.assertIn("repo-add", self.stub_calls())
        self.assertTrue((self.ws / "repository"
                         / "foo-bin-2.0-1-x86_64.pkg.tar.zst").exists())

    def test_setuid_artifact_rejected_by_validate_before_signing(self):
        self.previous("foo-bin", "1.0-1")
        self.incoming("foo-bin", "2.0-1", mode=0o4755)
        self.write_status(("foo-bin", "foo-bin", "1.0-1"))
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("setuid", result.stdout + result.stderr)
        self.assertIn("EVIDENCE_BUNDLE_BEGIN", result.stderr)
        self.assertNotIn("--detach-sign", self.stub_calls())

    def test_shell_lines_producer_failure_aborts_before_signing(self):
        self.previous("foo-bin", "1.0-1")
        self.incoming("foo-bin", "2.0-1", marker=b"new")
        self.write_status(("foo-bin", "foo-bin", "1.0-1"))
        real = self.ws / "scripts" / "catalog_allowlist_real.py"
        shutil.copy(self.ws / "scripts" / "catalog_allowlist.py", real)
        (self.ws / "scripts" / "catalog_allowlist.py").write_text(
            "import runpy, sys\n"
            "if len(sys.argv) > 3 and sys.argv[1] == 'shell-lines' "
            "and sys.argv[3] == 'incoming_groups':\n"
            "    sys.exit(42)\n"
            f"sys.argv[0] = {str(real)!r}\n"
            f"runpy.run_path({str(real)!r}, run_name='__main__')\n")
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to sign", result.stdout + result.stderr)
        self.assertNotIn("--detach-sign", self.stub_calls())
        self.assertNotIn("repo-add", self.stub_calls())
        self.assertNotIn("repo-remove", self.stub_calls())

    def test_status_only_publish_keeps_restored_db_and_files(self):
        self.previous("foo-bin", "2.0-1")
        repo = self.ws / "repository"
        for name in ("myrepo.db.tar.zst.sig", "myrepo.files.tar.zst",
                     "myrepo.files.tar.zst.sig"):
            (repo / name).write_bytes(b"restored")
        # Status carries a zombie: publish refreshes status only, runs
        # neither repo-add nor repo-remove, and must still materialize
        # .db/.files from the restored databases (no reset).
        self.write_status(("foo-bin", "foo-bin", "2.0-1"),
                          ("zombie", "zombie", "1.0-1"))
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("published=true", self.output())
        for name in ("myrepo.db", "myrepo.db.sig", "myrepo.files",
                     "myrepo.files.sig"):
            self.assertEqual((repo / name).read_bytes(), b"restored"
                             if name != "myrepo.db" else b"db", name)



class ReviewBlockerTests(unittest.TestCase):
    """B1 relabel, B3 split verify, B7 short key ID."""

    def test_pre_v2_status_hash_relabels_instead_of_noop_loop(self):
        import build_gate
        with tempfile.TemporaryDirectory() as tmp:
            catalog = make_catalog(tmp, {"foo-bin": srcinfo("foo-bin", pkgver="2.0")})
            folder = Path(tmp) / "packages" / "foo-bin"
            previous = [record("foo-bin", "foo-bin", "2.0-1",
                               directory="/repository")]
            for old_hash in (build_gate.v1_digest(folder),
                             build_gate.legacy_digest(folder)):
                entries = [{"name": "foo-bin", "pkgbase": "foo-bin",
                            "version": "2.0-1", "recipe_hash": old_hash}]
                # Same-version rebuild is dropped, yet the plan must
                # publish a status refresh relabelling to v2.
                plan = allowlist.plan_publish(
                    catalog,
                    [record("foo-bin", "foo-bin", "2.0-1", sha="b" * 64)],
                    previous, entries)
                self.assertEqual(plan["decision"], "publish", plan["errors"])
                self.assertTrue(plan["status_refresh"])
                self.assertIn("recipe_hash_relabel",
                              {w["code"] for w in plan["warnings"]})
            # Already v2: genuine noop.  Unknown hash (real recipe
            # change): never relabelled.
            for digest, decision in (
                    (build_gate.recipe_digest(folder), "noop"),
                    ("0" * 64, "noop")):
                entries = [{"name": "foo-bin", "pkgbase": "foo-bin",
                            "version": "2.0-1", "recipe_hash": digest}]
                plan = allowlist.plan_publish(catalog, [], previous, entries)
                self.assertEqual(plan["decision"], decision)
                self.assertNotIn("recipe_hash_relabel",
                                 {w["code"] for w in plan["warnings"]})

    def test_verify_split_pkgbase_entries(self):
        verify = load_script("verify-published.py")
        status = {"packages": [
            {"name": "foo", "pkgbase": "foo", "version": "1-1",
             "arch": "x86_64"},
            {"name": "foo-tools", "pkgbase": "foo", "version": "2-1",
             "arch": "x86_64"},
        ]}
        self.assertEqual(len(verify.find_packages(status, "foo")), 2)
        self.assertEqual(verify.find_package(status, "foo")["name"], "foo")
        status["packages"].append(dict(status["packages"][0]))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            verify.find_packages(status, "foo")

    def test_short_key_id_accepted(self):
        restore = load_script("restore-previous.py")
        self.assertEqual(
            restore.pinned_fingerprint({"REPO_GPG_KEY_ID": "abcd1234"}),
            "ABCD1234")
        self.assertEqual(
            restore.pinned_fingerprint(
                {"REPO_GPG_KEY_ID": "abcd 1234 efgh 5678".replace("efgh", "ef01")}),
            "ABCD1234EF015678")
        with self.assertRaises(SystemExit):
            restore.pinned_fingerprint({"REPO_GPG_KEY_ID": "abc123"})


if __name__ == "__main__":
    unittest.main()
