import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("auto_merge_gate", SCRIPTS / "auto-merge-gate.py")
gate = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = gate
spec.loader.exec_module(gate)


def pr(**overrides):
    base = {
        "user": {"login": "github-actions[bot]"},
        "base": {"ref": "main"},
        "head": {"sha": "abc", "repo": {"full_name": "o/r"}},
        "labels": [],
        "_repo": "o/r",
        "state": "open",
        "draft": False,
        "changed_files": 1,
    }
    base.update(overrides)
    return base


def files(patch="+pkgver=1.1\n-pkgver=1.0\n", name="packages/foo/PKGBUILD"):
    return [{"filename": name, "status": "modified", "patch": patch}]


class DecideTests(unittest.TestCase):
    def test_a_clean_bot_package_pr_merges(self):
        decision = gate.decide(pr(), files(), "package-intake/issue-7", "abc")
        self.assertTrue(decision["merge"])
        self.assertEqual(decision["pkgbase"], "foo")
        self.assertEqual(decision["issue_number"], "7")

    def test_a_human_author_is_held(self):
        decision = gate.decide(pr(user={"login": "someone"}), files(), "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])
        self.assertIn("not the automation bot", decision["reasons"][0])

    def test_a_stale_head_is_held(self):
        decision = gate.decide(pr(), files(), "automation/aur-recipe-updates", "different")
        self.assertFalse(decision["merge"])

    def test_outside_packages_is_held(self):
        decision = gate.decide(pr(), files(name="scripts/evil.py"), "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])
        self.assertIn("outside packages/", decision["reasons"][0])

    def test_an_install_scriptlet_is_held(self):
        decision = gate.decide(
            pr(), files(patch="+install=foo.install\n"), "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])

    def test_a_new_source_host_is_held(self):
        patch = "-source=(https://old.example/foo.tar.gz)\n+source=(https://new.example/foo.tar.gz)\n"
        decision = gate.decide(pr(), files(patch=patch), "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])
        self.assertIn("new source host", decision["reasons"][0])

    def test_a_new_package_introduces_its_source_host(self):
        added = [{"filename": "packages/foo/PKGBUILD", "status": "added",
                  "patch": "+source=(https://github.com/o/foo/releases/download/v1/foo.tar.gz)\n"}]
        decision = gate.decide(pr(), added, "package-intake/issue-7", "abc")
        self.assertTrue(decision["merge"])

    def test_a_new_bin_package_providing_its_base_name_merges(self):
        added = [{"filename": "packages/ferricone-bin/PKGBUILD", "status": "added",
                  "patch": "+provides=('ferricone')\n+conflicts=('ferricone')\n"}]
        decision = gate.decide(pr(), added, "package-intake/issue-11", "abc")
        self.assertTrue(decision["merge"])

    def test_a_new_bin_package_providing_something_else_holds(self):
        added = [{"filename": "packages/ferricone-bin/PKGBUILD", "status": "added",
                  "patch": "+provides=('python')\n"}]
        decision = gate.decide(pr(), added, "package-intake/issue-11", "abc")
        self.assertFalse(decision["merge"])

    def test_a_version_bump_on_the_same_host_merges(self):
        patch = "-source=(https://example.com/foo-1.0.tar.gz)\n+source=(https://example.com/foo-1.1.tar.gz)\n"
        decision = gate.decide(pr(), files(patch=patch), "automation/aur-recipe-updates", "abc")
        self.assertTrue(decision["merge"])

    def test_the_hold_label_holds(self):
        decision = gate.decide(pr(labels=[{"name": "no-auto-merge"}]), files(),
                               "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])


class BypassCorpusTests(unittest.TestCase):
    """Squad 11/32 bypasses: every one must hold with an autonomous
    disposition; legit bumps must still merge."""

    def decide(self, files, **pr_overrides):
        pr_overrides.setdefault("changed_files", len(files))
        return gate.decide(pr(**pr_overrides), files,
                           "automation/aur-recipe-updates", "abc")

    def assertHolds(self, files, needle, **pr_overrides):
        decision = self.decide(files, **pr_overrides)
        self.assertFalse(decision["merge"], decision)
        self.assertTrue(any(needle in r for r in decision["reasons"]), decision)
        self.assertIn("hold-autonomous", decision["disposition"])
        self.assertNotIn("human", " ".join(decision["reasons"]).lower())

    def test_missing_patch_holds(self):
        self.assertHolds([{"filename": "packages/foo/PKGBUILD", "status": "modified",
                           "patch": None}], "diff evidence is missing")
        self.assertHolds([{"filename": "packages/foo/PKGBUILD", "status": "modified"}],
                         "diff evidence is missing")

    def test_rename_from_outside_packages_holds(self):
        self.assertHolds(
            [{"filename": "packages/foo/PKGBUILD", "status": "renamed",
              "previous_filename": "scripts/evil.py", "patch": "+pkgver=1\n"}],
            "outside packages/")

    def test_deleted_pkgbuild_holds(self):
        self.assertHolds([{"filename": "packages/foo/PKGBUILD", "status": "removed",
                           "patch": "-pkgname=foo\n"}], "deletes the package recipe")

    def test_relation_append_multiline_declare_eval_hold(self):
        for patch in ("+provides+=('evil')\n", "+conflicts+=('evil')\n",
                      "+replaces+=('evil')\n", "+backup+=('etc/passwd')\n",
                      "+install+=foo.install\n",
                      " provides=(\n+  'evil'\n )\n",
                      " backup=(\n+  'etc/passwd'\n )\n",
                      "+declare -a provides=('evil')\n",
                      "+typeset -a conflicts=('evil')\n",
                      '+eval "provides=(\'evil\')"\n',
                      "+provides[0]='evil'\n"):
            with self.subTest(patch=patch):
                self.assertHolds(files(patch=patch), "provides" if "provides" in patch
                                 else "install/provides")

    def test_epoch_and_pkgname_change_hold(self):
        self.assertHolds(files(patch="-epoch=1\n+epoch=99\n"), "epoch=")
        self.assertHolds(files(patch="-pkgname=foo\n+pkgname=bar\n"), "pkgname=")
        self.assertHolds(files(patch=" pkgname=(\n-  'foo'\n+  'bar'\n )\n"), "pkgname=")

    def test_skip_checksum_holds(self):
        self.assertHolds(files(patch="-sha256sums=('aaa')\n+sha256sums=('SKIP')\n"), "SKIP")
        self.assertHolds(files(patch=" sha256sums=(\n+  'SKIP'\n )\n"), "SKIP")
        self.assertHolds(files(patch="+sha256sums = SKIP\n",
                               name="packages/foo/.SRCINFO"), "SKIP")

    def test_source_append_new_host_and_downgrades_hold(self):
        self.assertHolds(files(patch="+source+=('https://evil.example/x.tar.gz')\n"),
                         "new source host")
        self.assertHolds(files(patch="-source=('https://github.com/o/foo.git')\n"
                                     "+source=('git+ssh://git@github.com/o/foo.git')\n"),
                         "downgrades")
        self.assertHolds(files(patch="-source=('https://example.com/foo-1.tgz')\n"
                                     "+source=('http://example.com/foo-2.tgz')\n"),
                         "downgrades")
        self.assertHolds(files(patch="-_h=github.com\n+_h=evil.example\n"
                                     " source=(\"https://$_h/o/foo.tgz\")\n"),
                         "interpolated")

    def test_closed_draft_and_head_repo_hold(self):
        self.assertHolds(files(), "not open", state="closed")
        self.assertHolds(files(), "draft", draft=True)
        self.assertHolds(files(), "different repository",
                         head={"sha": "abc", "repo": None})
        self.assertHolds(files(), "different repository",
                         head={"sha": "abc", "repo": {"full_name": "evil/r"}})

    def test_truncated_file_list_holds(self):
        self.assertHolds(files(), "truncated", changed_files=9999)
        decision = gate.decide(pr(changed_files=None), files(),
                               "automation/aur-recipe-updates", "abc")
        self.assertFalse(decision["merge"])

    def test_legit_version_checksum_same_host_updates_merge(self):
        patch = ("-pkgver=1.0\n+pkgver=1.1\n"
                 "-source=('https://example.com/foo-1.0.tgz')\n"
                 "+source=('https://example.com/foo-1.1.tgz')\n"
                 "-sha256sums=('aaa')\n+sha256sums=('bbb')\n")
        self.assertTrue(self.decide(files(patch=patch))["merge"])
        # Comment mentioning a relation/host is not a change.
        self.assertTrue(self.decide(files(
            patch="+# provides=('evil') see https://evil.example\n+pkgver=1.1\n"))["merge"])

    def test_new_bin_provides_base_exception_kept(self):
        added = [{"filename": "packages/ferricone-bin/PKGBUILD", "status": "added",
                  "patch": "+pkgname=ferricone-bin\n+provides=('ferricone')\n"
                           "+conflicts=('ferricone=1.0')\n"
                           "+source=('https://github.com/o/f.tgz')\n"}]
        self.assertTrue(self.decide(added)["merge"])
        # Same provides added into an existing package (not all-added) holds.
        mixed = added + [{"filename": "packages/ferricone-bin/.SRCINFO",
                          "status": "modified", "patch": "+pkgver = 1.1\n"}]
        self.assertHolds(mixed, "provides")


class ReviewBlockerTests(unittest.TestCase):
    """R1 B1/H3/H4/H5 + M9: routine shapes merge, bypasses hold."""

    def decide(self, files):
        return gate.decide(pr(changed_files=len(files)), files,
                           "automation/aur-recipe-updates", "abc")

    def test_multi_package_aur_pr_merges_when_each_package_passes(self):
        entries = [files(name="packages/a/PKGBUILD")[0],
                 files(name="packages/b/PKGBUILD")[0],
                 files(name="packages/b/.SRCINFO", patch="-pkgver = 1\n+pkgver = 2\n")[0]]
        decision = self.decide(entries)
        self.assertTrue(decision["merge"], decision)
        # Consumer contract: "" = multi-package, no single pkgbase.
        self.assertEqual(decision["pkgbase"], "")

    def test_multi_package_one_bad_package_holds_whole_pr(self):
        entries = [files(name="packages/a/PKGBUILD")[0],
                 files(name="packages/b/PKGBUILD", patch="+provides=('evil')\n")[0]]
        decision = self.decide(entries)
        self.assertFalse(decision["merge"])
        self.assertTrue(any("packages/b/" in r for r in decision["reasons"]))

    def test_flectar_versioned_provides_and_tag_bump_merge(self):
        srcinfo = files(name="packages/flectar-mail-bin/.SRCINFO", patch=(
            "-pkgver = 0.1\n+pkgver = 0.2\n"
            "-\tprovides = flectar-mail=0.1\n+\tprovides = flectar-mail=0.2\n"))
        self.assertTrue(self.decide(srcinfo)["merge"], self.decide(srcinfo))
        pkgbuild = files(name="packages/flectar-mail-bin/PKGBUILD", patch=(
            "-_upstream_tag='0.1'\n+_upstream_tag='0.2'\n"
            " source=(\"https://github.com/flectar/mail/releases/download/"
            "v${_upstream_tag}/x.deb\")\n"))
        self.assertTrue(self.decide(pkgbuild)["merge"], self.decide(pkgbuild))

    def test_versioned_provides_introduction_or_other_name_holds(self):
        intro = files(name="packages/flectar-mail-bin/.SRCINFO",
                      patch="+\tprovides = flectar-mail=0.2\n")
        self.assertFalse(self.decide(intro)["merge"])
        other = files(name="packages/flectar-mail-bin/.SRCINFO", patch=(
            "-\tprovides = flectar-mail=0.1\n+\tprovides = pacman=0.2\n"))
        self.assertFalse(self.decide(other)["merge"])

    def test_omniroute_commit_bump_and_vcs_skip_merge(self):
        patch = ("-_commit=aaa111\n+_commit=bbb222\n"
                 " source=(\"omniroute-rust::git+https://github.com/TheCalmBoy/"
                 "omniroute-rust.git#commit=${_commit}\")\n"
                 " sha256sums=('SKIP')\n")
        decision = self.decide(files(name="packages/omniroute-rust/PKGBUILD", patch=patch))
        self.assertTrue(decision["merge"], decision)
        new = [{"filename": "packages/omniroute-rust/PKGBUILD", "status": "added",
                "patch": "+pkgname=omniroute-rust\n"
                         "+source=(\"x::git+https://github.com/o/r.git#commit=abc\")\n"
                         "+sha256sums=('SKIP')\n"}]
        self.assertTrue(self.decide(new)["merge"], self.decide(new))

    def test_tag_bump_with_slash_or_host_change_holds(self):
        slash = files(patch="-_commit=aaa\n+_commit=../evil\n"
                            " source=(\"https://github.com/o/r/${_commit}\")\n")
        self.assertFalse(self.decide(slash)["merge"])
        host = files(patch="-_upstream_tag=1\n+_upstream_tag=2\n"
                           "-source=('https://github.com/o/r/v${_upstream_tag}.tgz')\n"
                           "+source=('https://evil.example/o/r/v${_upstream_tag}.tgz')\n")
        self.assertFalse(self.decide(host)["merge"])

    def test_muselink_bump_with_existing_skip_merges_new_tarball_skip_holds(self):
        bump = files(name="packages/muselink-bin/PKGBUILD", patch=(
            "-pkgver=0.7.3\n+pkgver=0.7.4\n"
            " provides=('muselink' 'muse-connector')\n"
            " sha256sums=('abc'\n             'SKIP')\n"))
        self.assertTrue(self.decide(bump)["merge"], self.decide(bump))
        tarball = files(patch="-sha256sums=('aaa')\n+sha256sums=('SKIP')\n"
                              " source=('https://example.com/foo.tgz')\n")
        decision = self.decide(tarball)
        self.assertFalse(decision["merge"])
        self.assertTrue(any("SKIP" in r and "VCS" in r for r in decision["reasons"]))
        # Adding a VCS source with its SKIP to an existing package merges.
        vcs = files(patch="+source+=('x::git+https://github.com/o/r.git')\n"
                          "+sha256sums+=('SKIP')\n")
        # New host still holds (github.com not in removed): isolate SKIP.
        self.assertFalse(any("SKIP" in r for r in self.decide(vcs)["reasons"]))

    def test_missing_patch_status_filename_policy(self):
        def entry(name, status="modified", **kw):
            return {"filename": name, "status": status, "patch": None, **kw}
        self.assertTrue(self.decide([entry("packages/foo/icon.png", "added")])["merge"])
        self.assertTrue(self.decide([entry(
            "packages/foo/new.patch", "renamed",
            previous_filename="packages/foo/old.patch")])["merge"])
        self.assertTrue(self.decide([entry("packages/foo/README.md")])["merge"])
        for name in ("packages/foo/PKGBUILD", "packages/foo/.SRCINFO",
                     "packages/foo/package.toml", "packages/foo/fix.patch",
                     "packages/foo/run.sh"):
            with self.subTest(name=name):
                self.assertFalse(self.decide([entry(name)])["merge"])

    def test_remaining_bypasses_hold(self):
        for patch in (
                " source=('https://github.com/a.tgz')\n"
                "+source=('https://github.com/a.tgz' 'git@evil.example:b.git')\n",
                '+  "eval" "provides=(\'evil\')"\n',
                "+  read -a provides <<< 'evil'\n",
                "+  mapfile -t provides < /tmp/x\n",
                "+  declare -n ref=provides\n+  ref=('evil')\n",
                "-_s=aaa\n+_s=SKIP\n sha256sums=($_s)\n"
                " source=('https://example.com/foo.tgz')\n"):
            with self.subTest(patch=patch):
                self.assertFalse(self.decide(files(patch=patch))["merge"], patch)


if __name__ == "__main__":
    unittest.main()
