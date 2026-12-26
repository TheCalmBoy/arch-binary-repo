"""Deterministic signing allowlist, downgrade guard, deletion propagation.

The publish integration tests run the real publish-repository.sh,
catalog_allowlist.py and validate-package.py against stubbed
gpg/repo-add/repo-remove/bsdtar/zstd/pacman, so they need no Arch
tooling and assert exactly what would (and would not) be signed.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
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
        previous = [record("foo-bin", "foo-bin", "2.0-1",
                           directory="/repository"),
                    record("gone-bin", "gone-bin", "1.0-1",
                           directory="/repository"),
                    record("split", "split-oldmember", "1.0-1",
                           directory="/repository")]
        plan = self.plan(previous=previous, entries=status(
            ("foo-bin", "foo-bin", "2.0-1"), ("gone-bin", "gone-bin", "1.0-1"),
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


if __name__ == "__main__":
    unittest.main()
