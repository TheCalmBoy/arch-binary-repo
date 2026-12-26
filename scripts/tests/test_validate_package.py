import contextlib
import importlib.util
import io
import sys
import tarfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "validate-package.py"
SPEC = importlib.util.spec_from_file_location("validate_package", MODULE_PATH)
validate_package = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = validate_package
SPEC.loader.exec_module(validate_package)

PACKAGE = Path("demo-bin-1.0-1-x86_64.pkg.tar.zst")
ELF_HEAD = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 56


def payload(files=(), desktop=(), elves=(), elf_skipped=0):
    return {
        "files": list(files),
        "dirs": [],
        "links": [],
        "elves": list(elves),
        "elf_skipped": elf_skipped,
        "desktop": list(desktop),
    }


def tarball(entries):
    """Build an uncompressed in-memory tar stream; entries are (name, bytes) pairs."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in entries:
            if data is None:
                info = tarfile.TarInfo(name)
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
                continue
            if isinstance(data, tuple):
                info = tarfile.TarInfo(name)
                info.type = tarfile.SYMTYPE
                info.linkname = data[0]
                archive.addfile(info)
                continue
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    return buffer


@contextlib.contextmanager
def captured_warnings():
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        yield buffer
    for line in buffer.getvalue().splitlines():
        assert line.startswith("::warning::"), line


def warning_lines(buffer):
    return buffer.getvalue().splitlines()


class ElfInspectionTests(unittest.TestCase):
    def test_detects_elf_by_magic_bytes_only(self):
        self.assertTrue(validate_package.is_elf(b"\x7fELF"))
        self.assertTrue(validate_package.is_elf(ELF_HEAD))
        self.assertFalse(validate_package.is_elf(b"\x7fELG"))

    def test_parses_machine_from_readelf_header(self):
        header = "\n".join([
            "ELF Header:",
            "  Magic:   7f 45 4c 46 02 01 01 00",
            "  Class:                             ELF64",
            "  Machine:                           Advanced Micro Devices X86-64",
            "  Version:                           0x1",
        ])
        self.assertEqual(
            validate_package.parse_readelf_machine(header), "Advanced Micro Devices X86-64"
        )
        self.assertEqual(validate_package.parse_readelf_machine("ELF Header:\n"), "")

    def test_machine_matches_declared_architecture(self):
        matches = validate_package.elf_matches_arch
        self.assertTrue(matches("Advanced Micro Devices X86-64", "x86_64"))
        self.assertFalse(matches("AArch64", "x86_64"))
        self.assertFalse(matches("", "x86_64"))
        self.assertTrue(matches("AArch64", "any"))

    def test_extracts_linker_names_from_readelf_dynamic_output(self):
        text = "\n".join([
            "Dynamic section at offset 0x2dd0 contains 27 entries:",
            "  Tag        Type                         Name/Value",
            " 0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]",
            " 0x0000000000000001 (NEEDED)             Shared library: [libz.so.1]",
            " 0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]",
            " 0x000000000000001d (RUNPATH)            Library runpath: [/usr/lib]",
        ])
        self.assertEqual(
            validate_package.linker_names(text), ["libc.so.6", "libz.so.1"]
        )
        self.assertEqual(validate_package.linker_names("no dynamic section"), [])

    def test_naive_dynamic_section_is_ignored(self):
        self.assertEqual(
            validate_package.linker_names("There is no dynamic section in this file."), []
        )


class DesktopEntryTests(unittest.TestCase):
    def test_parses_first_value_per_key_and_skips_noise(self):
        entry = "\n".join([
            "# a comment",
            "[Desktop Entry]",
            "Type = Application",
            "Name=Demo",
            "Icon=demo",
            "Icon=ignored-second-value",
            "not-a-pair",
            "[Desktop Action Other]",
            "Exec=demo --other",
        ])
        parsed = validate_package.parse_desktop_entry(entry)
        self.assertEqual(parsed["Name"], "Demo")
        self.assertEqual(parsed["Icon"], "demo")
        self.assertEqual(parsed["Type"], "Application")
        self.assertNotIn("not-a-pair", parsed)

    def test_collects_every_icon_value(self):
        entry = "[Desktop Entry]\nIcon=demo\n[Desktop Action New]\nIcon=/usr/share/icons/demo.svg\n"
        self.assertEqual(
            validate_package.desktop_icons(entry),
            ["demo", "/usr/share/icons/demo.svg"],
        )
        self.assertEqual(validate_package.desktop_icons("[Desktop Entry]\nName=Demo\n"), [])

    def test_matches_icon_basename_and_stem(self):
        files = ["usr/share/icons/hicolor/48x48/apps/demo.png"]
        names = validate_package.icon_names(files)
        self.assertEqual(names, {"demo.png", "demo"})
        self.assertTrue(validate_package.icon_reference_matches("demo", files, names))
        self.assertTrue(validate_package.icon_reference_matches("demo.png", files, names))
        self.assertFalse(validate_package.icon_reference_matches("other", files, names))

    def test_matches_absolute_icon_path_inside_payload(self):
        files = ["usr/share/pixmaps/demo.svg"]
        names = validate_package.icon_names(files)
        self.assertTrue(
            validate_package.icon_reference_matches("/usr/share/pixmaps/demo.svg", files, names)
        )
        self.assertFalse(
            validate_package.icon_reference_matches("/usr/share/pixmaps/gone.svg", files, names)
        )

    def test_ignores_icons_outside_icon_roots(self):
        names = validate_package.icon_names(["usr/bin/demo", "usr/share/doc/demo/icon.png"])
        self.assertEqual(names, set())

    def test_warns_when_desktop_entries_ship_without_icons(self):
        state = payload(
            files=["usr/share/applications/demo.desktop"],
            desktop=[("usr/share/applications/demo.desktop", "Icon=demo\n")],
        )
        with captured_warnings() as buffer:
            validate_package.report_desktop_entries(PACKAGE, state)
        lines = warning_lines(buffer)
        self.assertEqual(len(lines), 1)
        self.assertIn("no usr/share/icons/", lines[0])

    def test_warns_for_icon_missing_from_payload(self):
        state = payload(
            files=[
                "usr/share/icons/hicolor/48x48/apps/demo.png",
                "usr/share/applications/demo.desktop",
            ],
            desktop=[("usr/share/applications/demo.desktop", "Icon=absent\n")],
        )
        with captured_warnings() as buffer:
            validate_package.report_desktop_entries(PACKAGE, state)
        lines = warning_lines(buffer)
        self.assertEqual(len(lines), 1)
        self.assertIn("Icon=absent", lines[0])

    def test_quiet_when_icon_is_shipped(self):
        state = payload(
            files=[
                "usr/share/icons/hicolor/scalable/apps/demo.svg",
                "usr/share/applications/demo.desktop",
            ],
            desktop=[("usr/share/applications/demo.desktop", "Icon=demo\n")],
        )
        with captured_warnings() as buffer:
            validate_package.report_desktop_entries(PACKAGE, state)
        self.assertEqual(warning_lines(buffer), [])


class LicenseTests(unittest.TestCase):
    def test_detects_license_files_only(self):
        self.assertTrue(
            validate_package.has_license_file(["usr/share/licenses/demo/LICENSE"])
        )
        self.assertFalse(validate_package.has_license_file(["usr/bin/demo"]))
        self.assertFalse(validate_package.has_license_file(["usr/share/licenses/"]))

    def test_custom_license_needs_no_license_file(self):
        self.assertFalse(validate_package.license_needs_warning([], ["custom"]))
        self.assertFalse(validate_package.license_needs_warning([], ["Custom:Proprietary"]))
        self.assertTrue(validate_package.license_needs_warning([], ["MIT"]))
        self.assertFalse(
            validate_package.license_needs_warning(
                ["usr/share/licenses/demo/LICENSE"], ["MIT"]
            )
        )

    def test_reports_missing_license_file(self):
        state = payload(files=["usr/bin/demo"])
        with captured_warnings() as buffer:
            validate_package.report_license(PACKAGE, state, {"license": ["Apache"]})
        lines = warning_lines(buffer)
        self.assertEqual(len(lines), 1)
        self.assertIn("usr/share/licenses/", lines[0])
        self.assertIn("Apache", lines[0])

    def test_quiet_when_license_file_is_shipped(self):
        state = payload(files=["usr/share/licenses/demo/LICENSE"])
        with captured_warnings() as buffer:
            validate_package.report_license(PACKAGE, state, {"license": ["MIT"]})
        self.assertEqual(warning_lines(buffer), [])


class MissingLibraryTests(unittest.TestCase):
    def test_provided_libraries_use_payload_basenames(self):
        self.assertEqual(
            validate_package.provided_libraries(
                ["usr/lib/libdemo.so.1", "usr/bin/demo", ""]
            ),
            {"libdemo.so.1", "demo"},
        )

    def test_reports_only_unpackaged_and_unresolvable_libraries(self):
        asked = []

        def resolve(soname):
            asked.append(soname)
            return soname == "libc.so.6"

        missing = validate_package.missing_libraries(
            ["libc.so.6", "libdemo.so.1", "libgone.so.9", "libgone.so.9"],
            {"libdemo.so.1"},
            resolve,
        )
        self.assertEqual(missing, ["libgone.so.9"])
        self.assertEqual(asked, ["libc.so.6", "libgone.so.9"])

    def test_resolver_failure_never_fails_the_build(self):
        def resolve(soname):
            raise OSError("pacman exploded")

        self.assertEqual(
            validate_package.missing_libraries(["libc.so.6"], set(), resolve), []
        )


class WarningTests(unittest.TestCase):
    def test_warn_prints_workflow_command(self):
        with captured_warnings() as buffer:
            validate_package.warn("something happened")
        self.assertEqual(warning_lines(buffer), ["::warning::something happened"])

    def test_missing_tool_is_announced_once(self):
        validate_package._warned_tools.clear()
        try:
            with captured_warnings() as buffer:
                validate_package.warn_tool_once("namcap", "namcap is not installed")
                validate_package.warn_tool_once("namcap", "namcap is not installed")
            self.assertEqual(len(warning_lines(buffer)), 1)
        finally:
            validate_package._warned_tools.clear()


class ElfArchitectureEnforcementTests(unittest.TestCase):
    def test_entry_point_architecture_is_detected(self):
        for member in ("usr/bin/demo", "opt/App/bin/App", "usr/sbin/tool"):
            with self.subTest(member=member):
                self.assertTrue(validate_package.is_entry_point_member(member))
        for member in (
            "opt/App/resources/app.asar.unpacked/node_modules/x/prebuilds/linux-arm64/x.node",
            "usr/lib/libdemo.so.1",
            "usr/share/demo/tool",
        ):
            with self.subTest(member=member):
                self.assertFalse(validate_package.is_entry_point_member(member))

    def test_mismatched_entry_point_aborts_validation(self):
        facts = [{"member": "usr/bin/demo", "entry_point": True, "machine": "AArch64", "needed": []}]
        with self.assertRaisesRegex(SystemExit, "entry point architecture does not match x86_64"):
            validate_package.enforce_elf_architecture(
                PACKAGE, payload(elves=[("usr/bin/demo", ELF_HEAD, True)]), facts, "x86_64"
            )

    def test_bundled_foreign_prebuild_is_only_a_warning(self):
        facts = [
            {"member": "usr/bin/demo", "entry_point": True,
             "machine": "Advanced Micro Devices X86-64", "needed": []},
            {"member": "opt/App/resources/app.asar.unpacked/node_modules/x/prebuilds/android-arm/x.node",
             "entry_point": False, "machine": "AArch64", "needed": []},
        ]
        with captured_warnings() as buffer:
            validate_package.enforce_elf_architecture(PACKAGE, payload(), facts, "x86_64")
        lines = warning_lines(buffer)
        self.assertEqual(len(lines), 1)
        self.assertIn("bundled non-x86_64 ELF file(s)", lines[0])

    def test_real_electron_payload_with_foreign_prebuilds_passes(self):
        """Pulse ships android-arm prebuilds; that must not fail an x86_64 package."""
        facts = [{"member": "usr/bin/demo", "entry_point": True,
                  "machine": "Advanced Micro Devices X86-64", "needed": []}]
        facts += [
            {"member": f"opt/App/resources/app.asar.unpacked/node_modules/n/prebuilds/{target}/n.node",
             "entry_point": False, "machine": machine, "needed": []}
            for target, machine in (("linux-arm64", "AArch64"), ("android-arm", "ARM"))
        ]
        with captured_warnings() as buffer:
            validate_package.enforce_elf_architecture(PACKAGE, payload(), facts, "x86_64")
        self.assertIn("2 bundled non-x86_64", " ".join(warning_lines(buffer)))

    def test_matching_elf_passes_and_reports_skipped_members(self):
        facts = [
            {"member": "usr/bin/demo", "entry_point": True,
             "machine": "Advanced Micro Devices X86-64", "needed": []}
        ]
        state = payload(elves=[("usr/bin/demo", ELF_HEAD, True)], elf_skipped=3)
        with captured_warnings() as buffer:
            validate_package.enforce_elf_architecture(PACKAGE, state, facts, "x86_64")
        lines = warning_lines(buffer)
        self.assertEqual(len(lines), 1)
        self.assertIn("skipped 3 more", lines[0])

    def test_any_architecture_is_not_constrained(self):
        facts = [{"member": "usr/share/demo/tool", "entry_point": False, "machine": "AArch64", "needed": []}]
        with captured_warnings() as buffer:
            validate_package.enforce_elf_architecture(
                PACKAGE, payload(), facts, "any"
            )
        self.assertEqual(warning_lines(buffer), [])


class PayloadScanTests(unittest.TestCase):
    def test_stream_scan_collects_elf_and_desktop_members(self):
        stream = tarball([
            ("./usr", None),
            ("./usr/bin/demo", ELF_HEAD),
            ("./usr/bin/runner", b"#!/bin/sh\n"),
            ("./usr/share/applications/demo.desktop", b"Icon=demo\n"),
            ("./usr/lib/libdemo.so.1", ("./libdemo.so.1.0",)),
        ])
        state = validate_package.scan_stream(stream)
        self.assertEqual(state["elves"], [("usr/bin/demo", ELF_HEAD, True)])
        self.assertEqual(
            state["desktop"], [("usr/share/applications/demo.desktop", "Icon=demo\n")]
        )
        self.assertIn("usr/bin/runner", state["files"])
        self.assertIn("usr", state["dirs"])
        self.assertEqual(state["links"], ["usr/lib/libdemo.so.1"])
        self.assertEqual(state["elf_skipped"], 0)

    def test_stream_scan_caps_elf_inspections(self):
        entries = [(f"./usr/lib/lib{index}.so", ELF_HEAD) for index in range(70)]
        state = validate_package.scan_stream(tarball(entries))
        self.assertEqual(len(state["elves"]), validate_package.MAX_ELF_INSPECTIONS)
        self.assertEqual(state["elf_skipped"], 70 - validate_package.MAX_ELF_INSPECTIONS)

    def test_stream_scan_ignores_uppercase_desktop_outside_applications(self):
        stream = tarball([("./usr/share/demo/readme.desktop", b"Icon=demo\n")])
        self.assertEqual(validate_package.scan_stream(stream)["desktop"], [])


class DependencyResolutionGateTests(unittest.TestCase):
    """The clean-install gate: unresolvable depends must fail the build."""

    def run_verify(self, unsatisfied, resolvable):
        import subprocess as sp
        from unittest import mock

        def fake_run(args, **kwargs):
            if args[:2] == ["pacman", "-T"]:
                return sp.CompletedProcess(args, 1, "\n".join(unsatisfied) + "\n", "")
            if args[:2] == ["pacman", "-S"]:
                ok = args[-1] in resolvable
                return sp.CompletedProcess(args, 0 if ok else 1, "", "")
            raise AssertionError(args)

        with mock.patch.object(validate_package.subprocess, "run", fake_run):
            validate_package.verify_dependencies(
                list(unsatisfied), own_packages={"omniroute-rust"})

    def test_unresolvable_dependency_fails(self):
        with self.assertRaises(SystemExit) as ctx:
            self.run_verify(["javascriptcoregtk-4.1"], resolvable=set())
        self.assertIn("javascriptcoregtk-4.1", str(ctx.exception))

    def test_own_repo_dependency_is_exempt(self):
        self.run_verify(["omniroute-rust>=1.2.3"], resolvable=set())

    def test_exact_pin_matching_sibling_recipe_is_exempt(self):
        import subprocess as sp
        from unittest import mock

        def fake_run(args, **kwargs):
            return sp.CompletedProcess(args, 1, "omniroute-rust=1.2.3-30\n", "")

        with mock.patch.object(validate_package.subprocess, "run", fake_run):
            validate_package.verify_dependencies(
                ["omniroute-rust=1.2.3-30"],
                own_versions={"omniroute-rust": "1.2.3-30"})

    def test_exact_pin_mismatching_sibling_recipe_fails(self):
        # A GUI pinning gateway -30 while the gateway recipe ships -31
        # is an uninstallable pair; the own-repo exemption must not
        # wave it through.
        import subprocess as sp
        from unittest import mock

        def fake_run(args, **kwargs):
            return sp.CompletedProcess(args, 1, "omniroute-rust=1.2.3-30\n", "")

        with mock.patch.object(validate_package.subprocess, "run", fake_run):
            with self.assertRaises(SystemExit) as ctx:
                validate_package.verify_dependencies(
                    ["omniroute-rust=1.2.3-30"],
                    own_versions={"omniroute-rust": "1.2.3-31"})
        self.assertIn("1.2.3-31", str(ctx.exception))

    def test_allowlisted_external_dependency_is_exempt(self):
        self.run_verify(["aria2-next-bin"], resolvable=set())

    def test_resolvable_but_not_installed_fails(self):
        with self.assertRaises(SystemExit):
            self.run_verify(["gtk3"], resolvable={"gtk3"})


class CatalogAllowlistTests(unittest.TestCase):
    """Artifact identity is bound to git .SRCINFO, never to itself."""

    SRCINFO = """pkgbase = foo-bin
\tpkgver = 2.0
\tpkgrel = 1
\tarch = x86_64
\tprovides = foo=2.0
\tconflicts = foo
\treplaces = foo-old
\tinstall = foo-bin.install

pkgname = foo-bin
"""

    def spec(self, arch="x86_64"):
        parsed = validate_package.parse_srcinfo(self.SRCINFO)
        return validate_package.srcinfo_spec(parsed, "foo-bin", arch=arch)

    def metadata(self, **overrides):
        metadata = {"pkgbase": ["foo-bin"], "pkgname": ["foo-bin"],
                    "pkgver": ["2.0-1"], "arch": ["x86_64"],
                    "provides": ["foo=2.0"], "conflict": ["foo"],
                    "replaces": ["foo-old"]}
        metadata.update(overrides)
        return metadata

    def test_declared_identity_and_relations_pass(self):
        errors = validate_package.check_artifact_against_spec(
            self.metadata(provides=["foo=2.0", "libfoo.so=1-64"]),
            self.spec(), "foo-bin-2.0-1-x86_64.pkg.tar.zst")
        self.assertEqual(errors, [])

    def test_extra_relations_version_arch_and_filename_rejected(self):
        cases = [
            ({"replaces": ["pacman"]}, "foo-bin-2.0-1-x86_64.pkg.tar.zst",
             "undeclared replaces 'pacman'"),
            ({"provides": ["pacman=7.0"]}, "foo-bin-2.0-1-x86_64.pkg.tar.zst",
             "undeclared provides"),
            ({"conflict": ["glibc"]}, "foo-bin-2.0-1-x86_64.pkg.tar.zst",
             "undeclared conflicts"),
            ({"pkgver": ["9.9-1"]}, "foo-bin-9.9-1-x86_64.pkg.tar.zst",
             "pkgver '9.9-1' != .SRCINFO '2.0-1'"),
            ({"arch": ["any"]}, "foo-bin-2.0-1-any.pkg.tar.zst",
             "arch 'any' is not in .SRCINFO"),
            ({}, "renamed.pkg.tar.zst", "filename 'renamed.pkg.tar.zst'"),
        ]
        for overrides, filename, needle in cases:
            with self.subTest(needle=needle):
                errors = validate_package.check_artifact_against_spec(
                    self.metadata(**overrides), self.spec(), filename)
                self.assertTrue(any(needle in error for error in errors),
                                errors)

    def test_undeclared_install_scriptlet_rejected_declared_required(self):
        spec = self.spec()
        self.assertEqual(validate_package.check_root_members(
            [".PKGINFO", ".MTREE", ".INSTALL", "usr/bin/foo"], spec), [])
        errors = validate_package.check_root_members(
            [".PKGINFO", ".MTREE", "usr/bin/foo"], spec)
        self.assertTrue(any("no .INSTALL" in error for error in errors))
        parsed = validate_package.parse_srcinfo(
            self.SRCINFO.replace("\tinstall = foo-bin.install\n", ""))
        bare = validate_package.srcinfo_spec(parsed, "foo-bin")
        errors = validate_package.check_root_members(
            [".PKGINFO", ".INSTALL", "usr/bin/foo"], bare)
        self.assertTrue(any("undeclared root member '.INSTALL'" in error
                            for error in errors), errors)

    def test_unsafe_modes(self):
        payload = {"modes": [("usr/bin/foo", 0o4755, "file"),
                             ("usr/bin/bar", 0o2755, "file"),
                             ("usr/share/foo", 0o777, "dir"),
                             ("var/tmp", 0o1777, "dir"),
                             ("var/lib/foo", 0o2770, "dir"),
                             ("usr/bin/baz", 0o755, "file")],
                   "special": ["dev/foo"]}
        errors = validate_package.unsafe_mode_entries(
            payload, "foo-bin", "foo-bin")
        self.assertEqual(len(errors), 4, errors)
        self.assertTrue(any("setuid/setgid file usr/bin/foo" in e
                            for e in errors))
        self.assertTrue(any("world-writable dir usr/share/foo" in e
                            for e in errors))
        self.assertTrue(any("special file member dev/foo" in e
                            for e in errors))

    def test_chromium_sandbox_is_the_only_setuid_exception(self):
        payload = {"modes": [("usr/lib/chromium/chrome-sandbox",
                              0o4755, "file")], "special": []}
        self.assertEqual(validate_package.unsafe_mode_entries(
            payload, "ungoogled-chromium-bin", "ungoogled-chromium-bin"), [])
        self.assertTrue(validate_package.unsafe_mode_entries(
            payload, "foo-bin", "foo-bin"))

    def test_scan_stream_records_modes_and_special_files(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            member = tarfile.TarInfo("usr/bin/foo")
            member.size = 1
            member.mode = 0o4755
            archive.addfile(member, io.BytesIO(b"x"))
            fifo = tarfile.TarInfo("run/foo")
            fifo.type = tarfile.FIFOTYPE
            archive.addfile(fifo)
        buffer.seek(0)
        state = validate_package.scan_stream(buffer)
        self.assertIn(("usr/bin/foo", 0o4755, "file"), state["modes"])
        self.assertEqual(state["special"], ["run/foo"])

    def test_parsers_agree_on_the_real_catalog(self):
        """validate-package.py is copied alone into intake preflight, so
        its parser is duplicated; this pins it to catalog_allowlist.py."""
        import sys as _sys
        scripts = Path(__file__).resolve().parents[1]
        _sys.path.insert(0, str(scripts))
        import catalog_allowlist
        catalog = catalog_allowlist.load_catalog(scripts.parent)
        self.assertIn("nyams-bin", catalog["packages"])
        for pkgbase, entry in catalog["packages"].items():
            parsed = validate_package.catalog_srcinfo(pkgbase)
            for pkgname, expected in entry["pkgnames"].items():
                actual = validate_package.srcinfo_spec(parsed, pkgname)
                self.assertEqual(actual, expected, f"{pkgbase}/{pkgname}")


if __name__ == "__main__":
    unittest.main()
