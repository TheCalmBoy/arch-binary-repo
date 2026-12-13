import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "inspect-appimage.py"
SPEC = importlib.util.spec_from_file_location("inspect_appimage", MODULE_PATH)
inspect_appimage_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = inspect_appimage_module
SPEC.loader.exec_module(inspect_appimage_module)
inspect_appimage = inspect_appimage_module.inspect_appimage
summarize_appdir = inspect_appimage_module.summarize_appdir
parse_unsquashfs_listing = inspect_appimage_module.parse_unsquashfs_listing
parse_desktop_entry = inspect_appimage_module.parse_desktop_entry

LISTING = """\
Parallel unsquashfs: Using 8 processors
16 inodes (24 blocks) to write

squashfs-root
squashfs-root/.DirIcon
squashfs-root/AppRun
squashfs-root/pacz.desktop
squashfs-root/usr
squashfs-root/usr/bin
squashfs-root/usr/bin/pacz
squashfs-root/usr/lib
squashfs-root/usr/lib/libpacz.so.1
squashfs-root/usr/share
squashfs-root/usr/share/applications
squashfs-root/usr/share/applications/pacz.desktop
squashfs-root/usr/share/icons
squashfs-root/usr/share/icons/hicolor
squashfs-root/usr/share/icons/hicolor/256x256
squashfs-root/usr/share/icons/hicolor/256x256/apps
squashfs-root/usr/share/icons/hicolor/256x256/apps/pacz.png
"""

DESKTOP = """\
[Desktop Entry]
Type=Application
Name=Pacz
Name[de]=Pacz
Exec=pacz %U
Icon=pacz
Categories=System;Utility;
Comment=Pacman wrapper

[Desktop Action update]
Name=Update
Exec=pacz -Syu
"""


class AppImageEvidenceTests(unittest.TestCase):
    def test_summarizes_appdir_inventory_and_desktop_fields(self):
        result = summarize_appdir(LISTING.splitlines(), desktop_text=DESKTOP, apprun_text="#!/bin/sh\n")

        self.assertEqual(result["member_count"], 7)
        self.assertEqual(result["appdir_top"], [".DirIcon", "AppRun", "pacz.desktop", "usr"])
        self.assertEqual(result["desktop_entry"], "pacz.desktop")
        self.assertEqual(result["desktop_fields"]["Name"], "Pacz")
        self.assertEqual(result["desktop_fields"]["Exec"], "pacz %U")
        self.assertEqual(result["desktop_fields"]["Icon"], "pacz")
        self.assertEqual(result["desktop_fields"]["Categories"], ["System", "Utility"])
        self.assertEqual(result["icons"], ["usr/share/icons/hicolor/256x256/apps/pacz.png"])
        self.assertEqual(result["apprun"], {"path": "AppRun", "present": True, "script": True})
        self.assertEqual(result["executables"], ["AppRun"])
        self.assertEqual(result["bundled_libraries"], ["usr/lib/libpacz.so.1"])
        self.assertFalse(result["looks_like_electron"])

    def test_detects_electron_bundle(self):
        members = [
            "squashfs-root/AppRun",
            "squashfs-root/chrome-sandbox",
            "squashfs-root/resources",
            "squashfs-root/resources/app.asar",
            "squashfs-root/usr/lib/libffmpeg.so.1",
            "squashfs-root/usr/lib/libnode.so",
        ]

        result = summarize_appdir(members)

        self.assertTrue(result["looks_like_electron"])
        self.assertEqual(
            result["bundled_libraries"],
            ["usr/lib/libffmpeg.so.1", "usr/lib/libnode.so"],
        )

    def test_rejects_unsafe_member_paths(self):
        for member in ("squashfs-root/../evil", "/etc/passwd", "../../outside"):
            with self.assertRaisesRegex(ValueError, "unsafe AppDir member"):
                summarize_appdir([member])

    def test_rejects_incomplete_inventory(self):
        with self.assertRaisesRegex(ValueError, "file list exceeded"):
            summarize_appdir(["squashfs-root/AppRun"], truncated=True)

    def test_long_listing_flags_only_regular_top_level_files(self):
        long_listing = "\n".join([
            "drwxr-xr-x pedi/pedi                39 2026-12-14 02:28 squashfs-root",
            "drwxr-xr-x pedi/pedi                28 2026-12-14 02:28 squashfs-root/usr",
            "drwxr-xr-x pedi/pedi                28 2026-12-14 02:28 squashfs-root/usr/bin",
            "-rwxr-xr-x pedi/pedi                18 2026-12-14 02:28 squashfs-root/usr/bin/pacz",
            "-rwxr-xr-x pedi/pedi                18 2026-12-14 02:28 squashfs-root/AppRun",
            "lrwxrwxrwx pedi/pedi                 5 2026-12-14 02:28 squashfs-root/pacz-link",
        ])

        entries = parse_unsquashfs_listing(long_listing)
        result = summarize_appdir(long_listing.splitlines())

        self.assertEqual([entry["path"] for entry in entries],
                         ["usr", "usr/bin", "usr/bin/pacz", "AppRun", "pacz-link"])
        self.assertEqual(result["executables"], ["AppRun"])

    def test_desktop_parser_ignores_localized_keys_and_caches_fields(self):
        fields = parse_desktop_entry(DESKTOP)

        self.assertEqual(fields["Name"], "Pacz")
        self.assertEqual(fields["Categories"], ["System", "Utility"])

    def test_degrades_when_unsquashfs_is_missing(self):
        handle = tempfile.NamedTemporaryFile(suffix=".AppImage", delete=False)
        handle.close()
        self.addCleanup(Path(handle.name).unlink)

        with mock.patch.object(inspect_appimage_module.shutil, "which", return_value=None):
            result = inspect_appimage(handle.name)

        self.assertFalse(result["available"])
        self.assertIn("unsquashfs", result["reason"])

    @unittest.skipUnless(shutil.which("unsquashfs") and shutil.which("mksquashfs"),
                         "squashfs-tools is not installed")
    def test_inspects_a_real_squashfs_image_without_executing_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            appdir = Path(temporary) / "AppDir"
            (appdir / "usr" / "bin").mkdir(parents=True)
            (appdir / "usr" / "share" / "icons" / "hicolor" / "256x256" / "apps").mkdir(parents=True)
            apprun = appdir / "AppRun"
            apprun.write_text("#!/bin/sh\nexec ./usr/bin/pacz \"$@\"\n", encoding="utf-8")
            apprun.chmod(0o755)
            (appdir / "pacz.desktop").write_text(DESKTOP, encoding="utf-8")
            (appdir / "usr" / "bin" / "pacz").write_text("", encoding="utf-8")
            (appdir / "usr" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "pacz.png").write_text("", encoding="utf-8")
            image = Path(temporary) / "pacz.AppImage"
            subprocess.run(["mksquashfs", str(appdir), str(image), "-noappend", "-quiet"],
                           check=True, capture_output=True)

            result = inspect_appimage(image)

        self.assertTrue(result["available"])
        self.assertEqual(result["reason"], "")
        self.assertEqual(result["desktop_fields"]["Name"], "Pacz")
        self.assertEqual(result["apprun"]["path"], "AppRun")
        self.assertTrue(result["apprun"]["present"])
        self.assertTrue(result["apprun"]["script"])
        self.assertIn("AppRun", result["executables"])
        self.assertTrue(result["icons"])


if __name__ == "__main__":
    unittest.main()
