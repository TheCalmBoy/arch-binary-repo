import hashlib
import importlib.util
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("sync_aur", SCRIPTS / "sync-aur.py")
assert SPEC is not None and SPEC.loader is not None
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)

sys.path.insert(0, str(SCRIPTS))
from aur_snapshot import OWNED_FILES, snapshot_fingerprint  # noqa: E402


class SnapshotSelectionTests(unittest.TestCase):
    def test_our_own_files_are_not_part_of_the_snapshot_comparison(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "PKGBUILD").write_text("pkgname=x\n", encoding="utf-8")
            (folder / "package.toml").write_text('pkgbase = "x"\n', encoding="utf-8")
            (folder / "RATIONALE.md").write_text("why\n", encoding="utf-8")
            self.assertEqual(set(module.files_below(folder, set(OWNED_FILES))), {"PKGBUILD"})

    def test_owned_files_cover_both_of_our_files(self):
        self.assertIn("package.toml", OWNED_FILES)
        self.assertIn("RATIONALE.md", OWNED_FILES)



REPO = SCRIPTS.parent


def fake_clone(upstream):
    def clone(pkgbase, checkout):
        shutil.copytree(upstream, checkout)
    return clone


class FakeUpstreamBumpTests(unittest.TestCase):
    """Blocker repro: a fake AUR bump must not wipe recorded local edits."""

    def sync(self, local, upstream):
        data = {"aur_pkgbase": local.name}
        with tempfile.TemporaryDirectory() as temporary:
            original = module._clone
            module._clone = fake_clone(upstream)
            try:
                return module.sync_one(local, data, temporary)
            finally:
                module._clone = original

    def test_hiddify_local_edits_survive_a_fake_upstream_bump(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            local = root / "local" / "hiddify-desktop-bin"
            shutil.copytree(REPO / "packages" / "hiddify-desktop-bin", local)
            overlay_install = (local / "overlay" / "hiddify-desktop-bin.install").read_bytes()
            upstream = root / "upstream"
            shutil.copytree(local, upstream)
            # Fake upstream 5.9.16: pkgrel back to 1, no patchelf
            # makedepend, its own (unhardened) .install and checksum,
            # and none of our owned files.
            for owned in ("package.toml", "repairs.toml", ".snapshot.sha256"):
                (upstream / owned).unlink()
            shutil.rmtree(upstream / "overlay")
            (upstream / "hiddify-desktop-bin.install").write_text(
                "# upstream install\n", encoding="utf-8")
            pkgbuild = (upstream / "PKGBUILD").read_text(encoding="utf-8")
            pkgbuild = pkgbuild.replace("pkgver=5.9.15", "pkgver=5.9.16")
            pkgbuild = pkgbuild.replace("pkgrel=2", "pkgrel=1")
            pkgbuild = pkgbuild.replace("makedepends=('patchelf')\n", "")
            pkgbuild = re.sub(r"(sha256sums=\('f907[0-9a-f]+'\n\s*')[0-9a-f]{64}(')",
                              r"\g<1>" + "b" * 64 + r"\g<2>", pkgbuild)
            (upstream / "PKGBUILD").write_text(pkgbuild, encoding="utf-8")
            srcinfo = (upstream / ".SRCINFO").read_text(encoding="utf-8")
            srcinfo = srcinfo.replace("pkgver = 5.9.15", "pkgver = 5.9.16")
            srcinfo = srcinfo.replace("pkgrel = 2", "pkgrel = 1")
            srcinfo = srcinfo.replace("\tmakedepends = patchelf\n", "")
            srcinfo = srcinfo.replace("hiddify-desktop-5.9.15.deb", "hiddify-desktop-5.9.16.deb")
            srcinfo = srcinfo.replace("download/v5.9.15/", "download/v5.9.16/")
            srcinfo = re.sub(r"(sha256sums = f907[0-9a-f]+\n\tsha256sums = )[0-9a-f]{64}",
                             r"\g<1>" + "b" * 64, srcinfo)
            (upstream / ".SRCINFO").write_text(srcinfo, encoding="utf-8")

            self.assertTrue(self.sync(local, upstream))
            pkgbuild = (local / "PKGBUILD").read_text(encoding="utf-8")
            srcinfo = (local / ".SRCINFO").read_text(encoding="utf-8")
            self.assertIn("pkgver=5.9.16", pkgbuild)
            # Local repair bump preserved sensibly: upstream 1 -> repaired 2.
            self.assertIn("pkgrel=2", pkgbuild)
            self.assertIn("\tpkgrel = 2", srcinfo)
            self.assertIn("makedepends=('patchelf')", pkgbuild)
            self.assertIn("\tmakedepends = patchelf", srcinfo)
            install = (local / "hiddify-desktop-bin.install").read_bytes()
            self.assertEqual(install, overlay_install)
            self.assertIn(b"getent", install)
            digest = hashlib.sha256(overlay_install).hexdigest()
            self.assertIn(digest, pkgbuild)
            self.assertIn(digest, srcinfo)
            self.assertNotIn("b" * 64, pkgbuild)
            self.assertTrue((local / "overlay" / "hiddify-desktop-bin.install").is_file())
            self.assertTrue((local / "repairs.toml").is_file())
            # Second sync against the same upstream: unchanged, no ratchet.
            self.assertFalse(self.sync(local, upstream))
            self.assertIn("pkgrel=2", (local / "PKGBUILD").read_text(encoding="utf-8"))

    def test_camoufox_depends_survives_a_fake_upstream_bump(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            local = root / "local" / "python-camoufox"
            shutil.copytree(REPO / "packages" / "python-camoufox", local)
            upstream = root / "upstream"
            shutil.copytree(local, upstream)
            for owned in ("package.toml", "repairs.toml", ".snapshot.sha256"):
                (upstream / owned).unlink()
            pkgbuild = (upstream / "PKGBUILD").read_text(encoding="utf-8")
            pkgbuild = pkgbuild.replace("pkgver=0.5.11", "pkgver=0.5.12")
            pkgbuild = pkgbuild.replace("pkgrel=3", "pkgrel=1")
            pkgbuild = pkgbuild.replace("depends=(python python-playwright python-camoucat)",
                                        "depends=(python)")
            (upstream / "PKGBUILD").write_text(pkgbuild, encoding="utf-8")
            srcinfo = (upstream / ".SRCINFO").read_text(encoding="utf-8")
            srcinfo = srcinfo.replace("pkgver = 0.5.11", "pkgver = 0.5.12")
            srcinfo = srcinfo.replace("pkgrel = 3", "pkgrel = 1")
            srcinfo = srcinfo.replace("\tdepends = python-playwright\n", "")
            srcinfo = srcinfo.replace("\tdepends = python-camoucat\n", "")
            srcinfo = srcinfo.replace("camoufox-0.5.11", "camoufox-0.5.12")
            (upstream / ".SRCINFO").write_text(srcinfo, encoding="utf-8")

            self.assertTrue(self.sync(local, upstream))
            pkgbuild = (local / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn("pkgver=0.5.12", pkgbuild)
            self.assertIn("pkgrel=2", pkgbuild)
            self.assertIn("python-playwright", pkgbuild)
            self.assertIn("python-camoucat", pkgbuild)
            self.assertIn("\tdepends = python-playwright",
                          (local / ".SRCINFO").read_text(encoding="utf-8"))
            self.assertFalse(self.sync(local, upstream))

    def test_overlay_files_are_not_snapshot_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "PKGBUILD").write_text("pkgname=x\n", encoding="utf-8")
            overlay = folder / "overlay"
            overlay.mkdir()
            (overlay / "x.install").write_text("ours\n", encoding="utf-8")
            self.assertEqual(set(module.files_below(folder, set(OWNED_FILES))),
                             {"PKGBUILD"})
            self.assertEqual(
                snapshot_fingerprint({"PKGBUILD": b"pkgname=x\n"}),
                snapshot_fingerprint(module.files_below(folder)))


if __name__ == "__main__":
    unittest.main()
