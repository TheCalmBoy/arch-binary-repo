"""Tests for scripts/doctor.py and scripts/generate-dashboard.py.

Fake trees only; the AUR lookup and .PKGINFO reader are stubbed, so no
network and no bsdtar are needed.
"""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


doctor = load("doctor", "doctor.py")
dashboard = load("generate_dashboard", "generate-dashboard.py")


def make_package(root, name, toml_extra="", pkgver="1.0", pkgrel="1",
                 srcinfo_pkgver=None, rationale=True):
    folder = root / "packages" / name
    folder.mkdir(parents=True)
    (folder / "PKGBUILD").write_text(
        f"pkgname={name}\npkgver={pkgver}\npkgrel={pkgrel}\narch=('x86_64')\n", encoding="utf-8")
    (folder / ".SRCINFO").write_text(
        f"pkgbase = {name}\n\tpkgver = {srcinfo_pkgver or pkgver}\n\tpkgrel = {pkgrel}\n\npkgname = {name}\n",
        encoding="utf-8")
    (folder / "package.toml").write_text(
        f'pkgbase = "{name}"\n' + toml_extra, encoding="utf-8")
    if rationale:
        (folder / "RATIONALE.md").write_text(f"Tracks upstream version {pkgver}.\n", encoding="utf-8")
    return folder


GITHUB_TOML = """source = "custom"
acquisition = "upstream-binary"
github_repo = "example/tool"
release_version_format = "v-strip"
release_asset = "tool-{pkgver}.tar.gz"
checksum_asset = "SHA256SUMS"
srcinfo_source = "https://example.invalid/{tag}/tool-{pkgver}.tar.gz"
build_method = "upstream_binary"
source_origin = "github_release"
"""

OPT_OUT_TOML = """source = "custom"
acquisition = "upstream-binary"
github_repo = "example/tool"
updater_opt_out = true
updater_opt_out_reason = "no checksum asset upstream"
updater_release_asset = "tool-{pkgver}.tar.gz"
build_method = "upstream_binary"
source_origin = "github_release"
"""

AUR_TOML = """source = "aur"
aur_pkgbase = "tool"
acquisition = "aur-recipe"
build_method = "source_build"
source_origin = "aur"
"""


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tracked_github_package_passes(self):
        make_package(self.root, "tool-bin", GITHUB_TOML)
        report = doctor.run(self.root)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["packages"][0]["state"], "tracked")

    def test_frozen_github_package_is_an_error(self):
        make_package(self.root, "tool-bin",
                     'source = "custom"\nacquisition = "upstream-binary"\n'
                     'build_method = "upstream_binary"\nsource_origin = "github_release"\n')
        report = doctor.run(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["packages"][0]["state"], "frozen")
        self.assertIn("silently frozen", report["errors"][0])

    def test_opt_out_is_stale_risk_warning_not_error(self):
        make_package(self.root, "tool-bin", OPT_OUT_TOML)
        report = doctor.run(self.root)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["packages"][0]["state"], "stale-risk")
        self.assertTrue(any("stale-risk" in w for w in report["warnings"]))

    def test_opt_out_with_release_asset_is_an_error(self):
        make_package(self.root, "tool-bin", OPT_OUT_TOML + 'release_asset = "tool.tar.gz"\n')
        report = doctor.run(self.root)
        self.assertFalse(report["ok"])
        self.assertTrue(any("updater_release_asset" in e for e in report["errors"]))

    def test_opt_out_without_reason_is_an_error(self):
        make_package(self.root, "tool-bin",
                     OPT_OUT_TOML.replace('updater_opt_out_reason = "no checksum asset upstream"\n', ""))
        self.assertFalse(doctor.run(self.root)["ok"])

    def test_identity_mismatch_is_an_error(self):
        make_package(self.root, "tool-bin", GITHUB_TOML, srcinfo_pkgver="2.0")
        report = doctor.run(self.root)
        self.assertFalse(report["ok"])
        self.assertTrue(any("pkgver" in e for e in report["errors"]))

    def test_missing_rationale_and_stale_rationale_warn(self):
        make_package(self.root, "tool-bin", GITHUB_TOML, rationale=False)
        report = doctor.run(self.root)
        self.assertTrue(report["ok"])
        self.assertTrue(any("no RATIONALE.md" in w for w in report["warnings"]))
        folder = self.root / "packages" / "tool-bin"
        (folder / "RATIONALE.md").write_text("Pinned at version 0.9 for reasons.\n", encoding="utf-8")
        report = doctor.run(self.root)
        self.assertTrue(any("possibly stale" in w for w in report["warnings"]))

    def test_bad_enum_and_pkgbase_mismatch_are_errors(self):
        make_package(self.root, "tool-bin", GITHUB_TOML.replace('"github_release"', '"ftp"'))
        self.assertFalse(doctor.run(self.root)["ok"])

    def test_json_output_and_exit_code(self):
        make_package(self.root, "tool-bin", GITHUB_TOML)
        self.assertEqual(doctor.main(["--root", str(self.root), "--json"]), 0)


    def test_git_source_package_is_tracked_not_stale_risk(self):
        # omniroute-rust/-gui shape: pinned git commit, followed outside
        # the release updater; doctor must not cry wolf on every run.
        folder = make_package(
            self.root, "omniroute-rust",
            'source = "custom"\nacquisition = "custom"\n'
            'build_method = "source_build"\nsource_origin = "git"\n')
        (folder / "PKGBUILD").write_text(
            "pkgname=omniroute-rust\npkgver=1.2.3\npkgrel=30\n"
            "source=(\"omniroute-rust::git+https://github.com/example/omniroute-rust.git#commit=abc\")\n",
            encoding="utf-8")
        (folder / ".SRCINFO").write_text(
            "pkgbase = omniroute-rust\n\tpkgver = 1.2.3\n\tpkgrel = 30\n\n"
            "pkgname = omniroute-rust\n", encoding="utf-8")
        report = doctor.run(self.root)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["packages"][0]["state"], "tracked")
        self.assertFalse(any("stale-risk" in w for w in report["warnings"]), report)

    def test_git_origin_without_a_git_source_is_stale_risk(self):
        make_package(self.root, "tool",
                     'source = "custom"\nacquisition = "custom"\n'
                     'build_method = "source_build"\nsource_origin = "git"\n')
        report = doctor.run(self.root)
        self.assertEqual(report["packages"][0]["state"], "stale-risk")
        self.assertTrue(any("stale-risk" in w for w in report["warnings"]))


class VercmpTests(unittest.TestCase):
    def test_vercmp(self):
        self.assertGreater(dashboard.vercmp("2.0-1", "1.9-1"), 0)
        self.assertLess(dashboard.vercmp("1.0-1", "1.0-2"), 0)
        self.assertEqual(dashboard.vercmp("1.0-1", "1.0-1"), 0)
        self.assertGreater(dashboard.vercmp("1:1.0-1", "9.9-9"), 0)
        self.assertLess(dashboard.vercmp("1.0beta-1", "1.0-1"), 0)
        self.assertGreater(dashboard.vercmp("159.0.8154.112-1", "159.0.8154.58-2"), 0)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "keys").mkdir()
        (self.root / "keys" / "README.md").write_text(
            "Fingerprint:\n\n```\n394F 275E 3772 D671 2500  9847 A8CB 77F6 A282 3A5A\n```\n",
            encoding="utf-8")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.infos = {}

    def tearDown(self):
        self.tmp.cleanup()

    def add_published(self, name, toml, version="1.0-1", desc="A <tool> & friends"):
        make_package(self.root, name, toml, pkgver=version.rsplit("-", 1)[0],
                     pkgrel=version.rsplit("-", 1)[1])
        filename = f"{name}-{version}-x86_64.pkg.tar.zst"
        (self.repo / filename).write_bytes(b"fake")
        self.infos[filename] = {
            "pkgname": name, "pkgbase": name, "pkgver": version,
            "pkgdesc": desc, "arch": "x86_64",
        }

    def generate(self, aur=lambda base: "unavailable", env=None):
        original_pkginfo, original_aur = dashboard.pkginfo, dashboard.latest_aur_version
        dashboard.pkginfo = lambda path: self.infos[Path(path).name]
        dashboard.latest_aur_version = aur
        try:
            entries = dashboard.collect_entries(
                self.repo, set(), self.root, "2026-12-26T00:00:00+00:00", aur_lookup=aur)
            dashboard.main([str(self.repo)], root=self.root, env=env or {})
        finally:
            dashboard.pkginfo, dashboard.latest_aur_version = original_pkginfo, original_aur
        status = json.loads((self.root / "status.json").read_text(encoding="utf-8"))
        page = (self.root / "index.html").read_text(encoding="utf-8")
        return entries, status, page

    def test_status_schema_generated_commit_and_unknown_not_false(self):
        self.add_published("tool-bin", GITHUB_TOML)
        _, status, page = self.generate(env={"GITHUB_SHA": "abc123",
                                              "GITHUB_REPOSITORY": "example/repo",
                                              "GITHUB_RUN_ID": "42"})
        self.assertEqual(status["schema"], 2)
        self.assertIn("generated_at", status)
        self.assertEqual(status["commit"], "abc123")
        self.assertEqual(status["run_url"], "https://github.com/example/repo/actions/runs/42")
        entry = status["packages"][0]
        # GitHub-release state is unknown here, never false/current.
        self.assertIsNone(entry["update_available"])
        self.assertEqual(entry["update_state"], "unknown")
        self.assertEqual(entry["install_command"], "sudo pacman -S myrepo/tool-bin")
        self.assertIn("Not checked here", page)
        self.assertIn("394F 275E", page)
        self.assertIn("pacman -Sl myrepo", page)
        self.assertIn('type="search"', page)
        self.assertIn("prefers-color-scheme: dark", page)
        self.assertIn("stale-banner", page)
        # Interpolated values are escaped.
        self.assertIn("A &lt;tool&gt; &amp; friends", page)
        self.assertNotIn("A <tool>", page)

    def test_opt_out_surfaces_stale_risk(self):
        self.add_published("tool-bin", OPT_OUT_TOML)
        _, status, page = self.generate()
        entry = status["packages"][0]
        self.assertEqual(entry["update_state"], "stale-risk")
        self.assertTrue(entry["stale_risk"])
        self.assertIsNone(entry["update_available"])
        self.assertIn("no checksum asset", entry["updater_opt_out_reason"])
        self.assertIn("Stale risk", page)

    def test_aur_update_states(self):
        self.add_published("tool", AUR_TOML)
        entries, _, _ = self.generate(aur=lambda base: "2.0-1")
        self.assertTrue(entries[0]["update_available"])
        self.assertEqual(entries[0]["update_state"], "update-available")
        entries, _, _ = self.generate(aur=lambda base: "0.9-1")
        self.assertFalse(entries[0]["update_available"])
        self.assertEqual(entries[0]["update_state"], "current")
        entries, _, _ = self.generate(aur=lambda base: "unavailable")
        self.assertIsNone(entries[0]["update_available"])
        self.assertEqual(entries[0]["update_state"], "unknown")

    def test_empty_repo_fails_closed(self):
        with self.assertRaises(SystemExit):
            dashboard.main([str(self.repo)], root=self.root, env={})
        self.assertFalse((self.root / "status.json").exists())

    def test_missing_repo_fails_closed(self):
        with self.assertRaises(SystemExit):
            dashboard.main([str(self.root / "nope")], root=self.root, env={})

    def test_explicit_delete_to_empty_generates_empty_dashboard(self):
        for kwargs in ({"argv": [str(self.repo), "--allow-empty"], "env": {}},
                       {"argv": [str(self.repo)],
                        "env": {"ARCH_REPO_ALLOW_MASS_DELETION": "1"}},
                       {"argv": [str(self.repo)],
                        "env": {"ARCH_REPO_ALLOW_EMPTY_REPO": "1"}}):
            with self.subTest(kwargs=kwargs):
                dashboard.main(root=self.root, **kwargs)
                status = json.loads(
                    (self.root / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(status["package_count"], 0)
                self.assertEqual(status["packages"], [])
                self.assertIn("0 packages",
                              (self.root / "index.html").read_text(encoding="utf-8"))

    def test_missing_repo_fails_closed_even_when_empty_allowed(self):
        # A missing directory is an accident, not a delete-to-empty.
        with self.assertRaises(SystemExit):
            dashboard.main([str(self.root / "nope"), "--allow-empty"],
                           root=self.root,
                           env={"ARCH_REPO_ALLOW_MASS_DELETION": "1"})


if __name__ == "__main__":
    unittest.main()
