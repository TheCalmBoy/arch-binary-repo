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
