import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "inspect-rpm.py"
SPEC = importlib.util.spec_from_file_location("inspect_rpm", MODULE_PATH)
inspect_rpm_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = inspect_rpm_module
SPEC.loader.exec_module(inspect_rpm_module)
inspect_rpm = inspect_rpm_module.inspect_rpm
summarize_rpm_payload = inspect_rpm_module.summarize_rpm_payload
parse_rpm_queryformat = inspect_rpm_module.parse_rpm_queryformat
split_rpm_requires = inspect_rpm_module.split_rpm_requires
bounded_pipeline_output = inspect_rpm_module.bounded_pipeline_output

QUERY_OUTPUT = """\
pacz
0.3.1-1
x86_64
MIT
https://github.com/TheCalmBoy/pacz
glibc
libc.so.6()(64bit)
/bin/sh
rpmlib(CompressedFileNames) <= 3.0.4-1
libpacz.so.1()(64bit)
rtld(GNU_HASH)
pacz-config
"""

PAYLOAD = """\
./
./usr/
./usr/bin/
./usr/bin/pacz
./opt/
./opt/pacz/
./opt/pacz/pacz
./opt/pacz/bin/
./opt/pacz/bin/pacz
./usr/share/
./usr/share/applications/
./usr/share/applications/pacz.desktop
./usr/lib/systemd/
./usr/lib/systemd/system/
./usr/lib/systemd/system/pacz.service
"""


class RpmPayloadEvidenceTests(unittest.TestCase):
    def test_parses_header_metadata_and_requires(self):
        metadata = parse_rpm_queryformat(QUERY_OUTPUT)

        self.assertEqual(metadata["name"], "pacz")
        self.assertEqual(metadata["version"], "0.3.1-1")
        self.assertEqual(metadata["arch"], "x86_64")
        self.assertEqual(metadata["license"], "MIT")
        self.assertEqual(metadata["url"], "https://github.com/TheCalmBoy/pacz")
        self.assertEqual(len(metadata["requires"]), 7)

    def test_splits_package_requires_from_capabilities(self):
        packages, non_packages = split_rpm_requires(parse_rpm_queryformat(QUERY_OUTPUT)["requires"])

        self.assertEqual(packages, ["glibc", "pacz-config"])
        self.assertEqual(non_packages, [
            "libc.so.6()(64bit)",
            "/bin/sh",
            "rpmlib(CompressedFileNames) <= 3.0.4-1",
            "libpacz.so.1()(64bit)",
            "rtld(GNU_HASH)",
        ])

    def test_summarizes_payload_layout(self):
        metadata = parse_rpm_queryformat(QUERY_OUTPUT)
        result = summarize_rpm_payload(PAYLOAD.splitlines(), metadata=metadata)

        self.assertEqual(result["name"], "pacz")
        self.assertEqual(result["member_count"], 5)
        self.assertEqual(result["top_level"], ["opt", "usr"])
        self.assertTrue(result["has_desktop_entry"])
        self.assertTrue(result["has_systemd_unit"])
        self.assertTrue(result["payload_under_opt"])
        self.assertEqual(result["executables"], ["opt/pacz/bin/pacz", "usr/bin/pacz"])
        self.assertEqual(result["requires"], ["glibc", "pacz-config"])

    def test_reports_missing_metadata_when_header_parse_is_impossible(self):
        result = summarize_rpm_payload(["./usr/bin/pacz"], metadata=None)

        self.assertEqual(result["name"], "")
        self.assertEqual(result["requires"], [])
        self.assertEqual(result["executables"], ["usr/bin/pacz"])

    def test_rejects_unsafe_payload_paths(self):
        for member in ("../evil", "./../evil", "/etc/shadow", "./usr/../../evil"):
            with self.assertRaisesRegex(ValueError, "unsafe RPM payload"):
                summarize_rpm_payload([member])

    def test_rejects_incomplete_payload_inventory(self):
        with self.assertRaisesRegex(ValueError, "file list exceeded"):
            summarize_rpm_payload(["./usr/bin/pacz"], truncated=True)

    def test_degrades_when_rpm2cpio_is_missing(self):
        handle = tempfile.NamedTemporaryFile(suffix=".rpm", delete=False)
        handle.close()
        self.addCleanup(Path(handle.name).unlink)

        def fake_which(name):
            return None if name == "rpm2cpio" else "/usr/bin/bsdtar"

        with mock.patch.object(inspect_rpm_module.shutil, "which", side_effect=fake_which):
            result = inspect_rpm(handle.name)

        self.assertFalse(result["available"])
        self.assertIn("rpm2cpio", result["reason"])

    @unittest.skipUnless(shutil.which("bsdtar"), "bsdtar is not installed")
    def test_streams_cpio_through_a_pipeline_without_a_shell(self):
        with tempfile.TemporaryDirectory() as temporary:
            payload = Path(temporary) / "payload"
            (payload / "usr" / "bin").mkdir(parents=True)
            (payload / "usr" / "bin" / "pacz").write_text("", encoding="utf-8")
            archive = Path(temporary) / "payload.cpio"
            subprocess.run(["bsdtar", "--format=newc", "-cf", str(archive), "-C", str(payload), "."],
                           check=True, capture_output=True)

            listing, truncated = bounded_pipeline_output(
                ["cat", str(archive)], ["bsdtar", "-tf", "-"], 64 * 1024)

        result = summarize_rpm_payload(listing.splitlines())
        self.assertFalse(truncated)
        self.assertEqual(result["member_count"], 1)
        self.assertEqual(result["executables"], ["usr/bin/pacz"])


if __name__ == "__main__":
    unittest.main()
