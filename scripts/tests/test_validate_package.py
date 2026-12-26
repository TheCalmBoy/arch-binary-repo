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


def payload(files=(), desktop=(), elves=(), elf_skipped=0,
            elf_skipped_entry_points=0, links=(), link_targets=(),
            dirs=(), modes=(), special=()):
    return {
        "files": list(files),
        "dirs": list(dirs),
        "links": list(links),
        "link_targets": list(link_targets),
        "elves": list(elves),
        "elf_bytes": 0,
        "elf_skipped": elf_skipped,
        "elf_skipped_entry_points": elf_skipped_entry_points,
        "desktop": list(desktop),
        "modes": list(modes),
        "special": list(special),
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
                if len(data) == 2 and data[0] == "hardlink":
                    info.type = tarfile.LNKTYPE
                    info.linkname = data[1]
                else:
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

    def test_warn_sanitizes_workflow_command_injection(self):
        with captured_warnings() as buffer:
            validate_package.warn(
                "member usr/bin/x\n::error::fake\r\n::add-mask::secret%0A")
        lines = warning_lines(buffer)
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("::warning::member usr/bin/x"))
        self.assertIn("%0A::error::fake%0D%0A::add-mask::secret%250A",
                      lines[0])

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
        self.assertIn("skipped 3 bundled", lines[0])

    def test_unreadable_entry_point_machine_fails_closed(self):
        facts = [{"member": "usr/bin/demo", "entry_point": True,
                  "machine": "", "needed": []}]
        with self.assertRaisesRegex(SystemExit, "unreadable ELF header"):
            validate_package.enforce_elf_architecture(
                PACKAGE, payload(elves=[("usr/bin/demo", ELF_HEAD, True)]),
                facts, "x86_64")

    def test_unreadable_bundled_machine_is_only_a_warning(self):
        facts = [{"member": "usr/lib/libdemo.so", "entry_point": False,
                  "machine": "", "needed": []}]
        with captured_warnings() as buffer:
            validate_package.enforce_elf_architecture(
                PACKAGE, payload(), facts, "x86_64")
        self.assertEqual(len(warning_lines(buffer)), 1)

    def test_cap_skipped_entry_point_fails_closed(self):
        # Padding with benign entry points must not push the 65th,
        # foreign-arch one past the gate: skipped entry points error.
        state = payload(elf_skipped=1, elf_skipped_entry_points=1)
        with self.assertRaisesRegex(SystemExit, "exceeded the inspection caps"):
            validate_package.enforce_elf_architecture(
                PACKAGE, state, [], "x86_64")

    def test_uninspected_entry_point_fails_closed(self):
        # e.g. readelf missing: payload has an entry ELF, facts do not.
        state = payload(elves=[("usr/bin/demo", ELF_HEAD, True)])
        with self.assertRaisesRegex(SystemExit, "not inspected"):
            validate_package.enforce_elf_architecture(
                PACKAGE, state, [], "x86_64")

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
        # Beyond the full-retention cap, bundled ELFs are skipped
        # (advisory only); entry points are header-inspected below.
        count = validate_package.MAX_ELF_INSPECTIONS + 70
        entries = [(f"./usr/lib/lib{index}.so", ELF_HEAD)
                   for index in range(count)]
        state = validate_package.scan_stream(tarball(entries))
        self.assertEqual(len(state["elves"]),
                         validate_package.MAX_ELF_INSPECTIONS)
        self.assertEqual(state["elf_skipped"], 70)

    def test_many_entry_points_are_header_inspected_not_refused(self):
        # B5: >64 helpers under bin/ is a legit -bin shape.
        head = bytearray(ELF_HEAD)
        head[18:20] = (62).to_bytes(2, "little")  # x86-64
        entries = [(f"./opt/app/bin/tool{index}", bytes(head))
                   for index in range(600)]
        state = validate_package.scan_stream(tarball(entries))
        self.assertEqual(len(state["elves"]), 600)
        self.assertEqual(state["elf_skipped_entry_points"], 0)
        facts = validate_package.inspect_elfs(state)
        self.assertEqual(len(facts), 600)
        validate_package.enforce_elf_architecture(
            PACKAGE, state, facts, "x86_64")

    def test_huge_entry_point_is_header_inspected_not_refused(self):
        head = bytearray(ELF_HEAD)
        head[18:20] = (62).to_bytes(2, "little")
        big = bytes(head) + b"\0" * (validate_package.MAX_ELF_BYTES + 1)
        state = validate_package.scan_stream(
            tarball([("./usr/bin/big", big)]))
        self.assertEqual(state["elf_skipped_entry_points"], 0)
        self.assertEqual(state["elf_header_only"], ["usr/bin/big"])
        facts = validate_package.inspect_elfs(state)
        self.assertIn("X86-64", facts[0]["machine"])
        validate_package.enforce_elf_architecture(
            PACKAGE, state, facts, "x86_64")

    def test_stream_scan_records_structured_link_targets(self):
        stream = tarball([
            ("./usr/lib/libdemo.so.1.0", b"x"),
            ("./usr/lib/libdemo.so.1", ("libdemo.so.1.0",)),
            ("./usr/bin/demo", ("hardlink", "usr/lib/libdemo.so.1.0")),
            (".//.INSTALL", ("usr/share/evil.sh",)),
        ])
        state = validate_package.scan_stream(stream)
        self.assertIn(("usr/lib/libdemo.so.1", "libdemo.so.1.0", "symlink"),
                      state["link_targets"])
        self.assertIn(("usr/bin/demo", "usr/lib/libdemo.so.1.0", "hardlink"),
                      state["link_targets"])
        # Normalized spelling: .//.INSTALL is the root member.
        self.assertIn(".INSTALL", state["links"])

    def test_link_targets_escape_check(self):
        state = payload(link_targets=[
            ("usr/lib/ok.so", "libdemo.so.1.0", "symlink"),
            ("usr/lib/abs.so", "/usr/lib/libdemo.so.1.0", "symlink"),
            ("usr/bin/demo", "usr/lib/libdemo.so.1.0", "hardlink"),
        ])
        members = [".PKGINFO", "usr/lib/libdemo.so.1.0", "usr/lib/ok.so",
                   "usr/lib/abs.so", "usr/bin/demo"]
        errors, warnings = validate_package.check_link_targets(state, members)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        escaping = payload(link_targets=[
            ("usr/lib/evil.so", "../../../../etc/passwd", "symlink"),
            ("usr/bin/evil", "/etc/passwd", "hardlink"),
            ("usr/bin/gone", "usr/lib/not-shipped.so", "hardlink"),
        ])
        errors, _ = validate_package.check_link_targets(escaping, members)
        self.assertEqual(len(errors), 3, errors)

    def test_stream_scan_ignores_uppercase_desktop_outside_applications(self):
        stream = tarball([("./usr/share/demo/readme.desktop", b"Icon=demo\n")])
        self.assertEqual(validate_package.scan_stream(stream)["desktop"], [])


class DependencyResolutionGateTests(unittest.TestCase):
    """The clean-install gate: unresolvable depends must fail the build."""

    def run_verify(self, unsatisfied, resolvable,
                   own_versions={"omniroute-rust": "1.2.3-30"}):
        import subprocess as sp
        from unittest import mock

        def fake_run(args, **kwargs):
            if args[:2] == ["pacman", "-T"]:
                return sp.CompletedProcess(args, 1, "\n".join(unsatisfied) + "\n", "")
            if args[:2] == ["pacman", "-S"]:
                ok = args[-1] in resolvable
                return sp.CompletedProcess(args, 0 if ok else 1, "", "")
            raise AssertionError(args)

        with captured_warnings():
            with mock.patch.object(validate_package.subprocess, "run", fake_run):
                validate_package.verify_dependencies(
                    list(unsatisfied), own_versions=own_versions)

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

        with captured_warnings():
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

        with captured_warnings():
            with mock.patch.object(validate_package.subprocess, "run", fake_run):
                with self.assertRaises(SystemExit) as ctx:
                    validate_package.verify_dependencies(
                        ["omniroute-rust=1.2.3-30"],
                        own_versions={"omniroute-rust": "1.2.3-31"})
        self.assertIn("1.2.3-31", str(ctx.exception))

    def test_allowlisted_external_dependency_is_exempt(self):
        self.run_verify(["aria2-next-bin"], resolvable=set())

    def test_own_dependency_operator_matrix(self):
        satisfied = validate_package.own_dependency_satisfied
        sibling = {"sibling": "1.2.3-30"}
        for dependency, expected in [
                ("sibling", True), ("sibling=1.2.3-30", True),
                ("sibling = 1.2.3-30", True), ("sibling=1.2.3", True),
                ("sibling>=1.2.3", True), ("sibling>1.2.2", True),
                ("sibling<=1.2.3-30", True), ("sibling<1.2.4", True),
                ("sibling>=999", False), ("sibling>99.0", False),
                ("sibling<0.1", False), ("sibling<=1.2.3-29", False),
                ("sibling = 9.9-9", False), ("sibling>=;rm", False),
                ("other>=999", None), ("other", None)]:
            with self.subTest(dependency=dependency):
                self.assertIs(satisfied(dependency, sibling), expected)

    def test_own_dependency_epoch_pins(self):
        satisfied = validate_package.own_dependency_satisfied
        epoch_sibling = {"sibling": "1:1.0-1"}
        self.assertIs(satisfied("sibling=1:1.0-1", epoch_sibling), True)
        self.assertIs(satisfied("sibling=1.0-1", epoch_sibling), False)
        self.assertIs(satisfied("sibling>=2:0", epoch_sibling), False)
        self.assertIs(satisfied("sibling>0:999", epoch_sibling), True)
        # An epoch pin against a no-epoch sibling must not pass either.
        self.assertIs(satisfied("sibling=1:1.2.3-30",
                                {"sibling": "1.2.3-30"}), False)

    def test_vercmp_ordering(self):
        vercmp = validate_package.vercmp
        self.assertEqual(vercmp("1:0.1-1", "9.9-9"), 1)
        self.assertEqual(vercmp("1.0~rc1-1", "1.0-1"), -1)
        self.assertEqual(vercmp("1.10-1", "1.9-1"), 1)
        self.assertEqual(vercmp("1.2.3-30", "1.2.3-30"), 0)
        self.assertEqual(vercmp("1.2.3-30", "1.2.3"), 0)
        with self.assertRaises(ValueError):
            vercmp("1.0;rm", "1.0")

    def test_impossible_own_constraint_fails_the_gate(self):
        for dependency in ("omniroute-rust>=999", "omniroute-rust<0.1",
                           "omniroute-rust = 9.9-9"):
            with self.subTest(dependency=dependency):
                with self.assertRaises(SystemExit):
                    self.run_verify([dependency], resolvable=set())

    def test_versioned_external_dependency_fails_closed(self):
        with self.assertRaises(SystemExit):
            self.run_verify(["aria2-next-bin>=999"], resolvable=set())

    def test_versioned_own_dependency_without_recipe_version_fails(self):
        import subprocess as sp
        from unittest import mock

        def fake_run(args, **kwargs):
            return sp.CompletedProcess(
                args, 1, "omniroute-rust>=1.2.3\n", "")

        with captured_warnings():
            with mock.patch.object(validate_package.subprocess, "run",
                                   fake_run):
                with self.assertRaises(SystemExit):
                    validate_package.verify_dependencies(
                        ["omniroute-rust>=1.2.3"],
                        own_packages={"omniroute-rust"})

    def test_own_package_versions_include_epoch_and_splits(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sibling").mkdir()
            (root / "sibling" / ".SRCINFO").write_text(
                "pkgbase = sibling\n\tepoch = 2\n\tpkgver = 1.0\n"
                "\tpkgrel = 3\n\tarch = x86_64\n\npkgname = sibling\n\n"
                "pkgname = sibling-tools\n")
            versions = validate_package.own_package_versions(root)
        self.assertEqual(versions, {"sibling": "2:1.0-3",
                                    "sibling-tools": "2:1.0-3"})

    def test_resolvable_but_not_installed_fails(self):
        with self.assertRaises(SystemExit):
            self.run_verify(["gtk3"], resolvable={"gtk3"})


class CatalogAllowlistTests(unittest.TestCase):
    """Artifact identity is bound to git .SRCINFO, never to itself."""

    SRCINFO = """pkgbase = foo-bin
\tpkgver = 2.0
\tpkgrel = 1
\tarch = x86_64
\tdepends = glibc
\tdepends = libbar.so=1-64
\toptdepends = bar: for barring
\tgroups = foo-group
\tbackup = etc/foo.conf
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
                    "depend": ["glibc", "libbar.so=1-64"],
                    "optdepend": ["bar: for barring"],
                    "group": ["foo-group"], "backup": ["etc/foo.conf"],
                    "provides": ["foo=2.0"], "conflict": ["foo"],
                    "replaces": ["foo-old"]}
        metadata.update(overrides)
        return metadata

    def test_declared_identity_and_relations_pass(self):
        errors = validate_package.check_artifact_against_spec(
            self.metadata(provides=["foo=2.0", "libfoo.so=1-64"]),
            self.spec(), "foo-bin-2.0-1-x86_64.pkg.tar.zst",
            payload_files=["usr/lib/libfoo.so.1.2", "usr/bin/foo"])
        self.assertEqual(errors, [])

    def test_undeclared_soname_provides_need_payload_backing(self):
        cases = [
            # The dependency-hijack shape: no shipped libssl at all.
            (["foo=2.0", "libssl.so=999"], ["usr/bin/foo"]),
            (["foo=2.0", "libc.so.6=>=999"], ["usr/lib/libc.so.6"]),
            (["foo=2.0", "evil.so=1;rm"], ["usr/lib/evil.so.1"]),
            # "Backed" only by a doc file is not a shipped library.
            (["foo=2.0", "libssl.so=3-64"],
             ["usr/share/doc/libssl.so.3"]),
            # No payload evidence at all fails closed.
            (["foo=2.0", "libfoo.so=1-64"], None),
        ]
        for provides, payload_files in cases:
            with self.subTest(provides=provides):
                errors = validate_package.check_artifact_against_spec(
                    self.metadata(provides=provides), self.spec(),
                    "foo-bin-2.0-1-x86_64.pkg.tar.zst",
                    payload_files=payload_files)
                self.assertTrue(
                    any("undeclared provides" in e for e in errors), errors)
        # A symlink under usr/lib backing the claim is legitimate.
        errors = validate_package.check_artifact_against_spec(
            self.metadata(provides=["foo=2.0", "libfoo.so=1-64"]),
            self.spec(), "foo-bin-2.0-1-x86_64.pkg.tar.zst",
            payload_files=["usr/lib/libfoo.so.1"])
        self.assertEqual(errors, [])

    def test_depends_optdepends_groups_backup_bound_to_srcinfo(self):
        cases = [
            ({"depend": ["glibc", "libbar.so=1-64", "openssh"]},
             "undeclared depends 'openssh'"),
            ({"depend": ["glibc"]}, "declared depends 'libbar.so=1-64'"),
            ({"depend": ["glibc", "glibc", "libbar.so=1-64"]},
             "duplicate .PKGINFO depend"),
            ({"optdepend": ["bar: for barring", "evil: nope"]},
             "undeclared optdepends 'evil: nope'"),
            ({"group": ["base-devel"]}, "undeclared groups 'base-devel'"),
            ({"group": []}, "declared groups 'foo-group'"),
            ({"backup": ["etc/passwd"]}, "undeclared backup 'etc/passwd'"),
            ({"backup": []}, "declared backup 'etc/foo.conf'"),
        ]
        for overrides, needle in cases:
            with self.subTest(needle=needle):
                errors = validate_package.check_artifact_against_spec(
                    self.metadata(**overrides), self.spec(),
                    "foo-bin-2.0-1-x86_64.pkg.tar.zst",
                    payload_files=["usr/bin/foo"])
                self.assertTrue(any(needle in e for e in errors), errors)
        # A makepkg-generated soname depend beyond the declaration is
        # the one legitimate artifact-only depend.
        errors = validate_package.check_artifact_against_spec(
            self.metadata(depend=["glibc", "libbar.so=1-64",
                                  "libbaz.so=2-64"]),
            self.spec(), "foo-bin-2.0-1-x86_64.pkg.tar.zst",
            payload_files=["usr/bin/foo"])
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

    def test_duplicate_and_variant_root_members_rejected(self):
        spec = self.spec()
        cases = [
            [".PKGINFO", ".PKGINFO", ".INSTALL", "usr/bin/foo"],
            [".PKGINFO", ".INSTALL", "././.INSTALL", "usr/bin/foo"],
            [".PKGINFO", ".//.INSTALL", ".INSTALL", "usr/bin/foo"],
            ["./.PKGINFO", ".PKGINFO", ".INSTALL", "usr/bin/foo"],
            [".PKGINFO", ".INSTALL", "usr/bin/foo", "usr/bin/foo"],
        ]
        for members in cases:
            with self.subTest(members=members):
                errors = validate_package.check_root_members(members, spec)
                self.assertTrue(any("duplicate archive member" in e
                                    for e in errors), errors)
        # A normalized variant of an undeclared scriptlet is still one.
        parsed = validate_package.parse_srcinfo(
            self.SRCINFO.replace("\tinstall = foo-bin.install\n", ""))
        bare = validate_package.srcinfo_spec(parsed, "foo-bin")
        for variant in (".//.INSTALL", "././.INSTALL", ".INSTALL/"):
            with self.subTest(variant=variant):
                errors = validate_package.check_root_members(
                    [".PKGINFO", variant, "usr/bin/foo"], bare)
                self.assertTrue(any("undeclared root member '.INSTALL'" in e
                                    for e in errors), errors)

    def test_install_symlink_and_nonregular_root_members_rejected(self):
        spec = self.spec()
        members = [".PKGINFO", ".MTREE", ".INSTALL", "usr/bin/foo",
                   "usr/share/evil.sh"]
        state = payload(files=[".PKGINFO", ".MTREE", "usr/bin/foo",
                               "usr/share/evil.sh"],
                        links=[".INSTALL"])
        errors = validate_package.check_root_members(members, spec, state)
        self.assertTrue(any("'.INSTALL' is a symlink/hardlink" in e
                            for e in errors), errors)
        state = payload(files=[".INSTALL", "usr/bin/foo"],
                        dirs=[".PKGINFO"])
        errors = validate_package.check_root_members(members, spec, state)
        self.assertTrue(any("'.PKGINFO' is not a regular file" in e
                            for e in errors), errors)
        state = payload(files=[".PKGINFO", ".MTREE", ".INSTALL",
                               "usr/bin/foo", "usr/share/evil.sh"])
        self.assertEqual(
            validate_package.check_root_members(members, spec, state), [])

    def test_payload_path_policy(self):
        spec = self.spec()
        base = [".PKGINFO", ".INSTALL"]
        for member in ("evil", "evil.sh", "bin/bash", "sbin/init",
                       "lib/libfoo.so", "lib64/libfoo.so", "etc/shadow",
                       "etc/passwd", "etc/sudoers", "usr/.INSTALL",
                       "usr/share/.PKGINFO", "share/foo"):
            with self.subTest(member=member):
                errors = validate_package.check_root_members(
                    base + [member], spec)
                self.assertTrue(errors, member)
        for member in ("usr/bin/foo", "etc/foo.conf", "var/lib/foo/state",
                       "opt/foo/foo", "usr/lib/libfoo.so.1", "tmp/",
                       "boot/vmlinuz-foo"):
            with self.subTest(member=member):
                self.assertEqual(validate_package.check_root_members(
                    base + [member], spec), [])
        # A root-level regular file hiding behind an allowed dir name.
        state = payload(files=[".PKGINFO", ".INSTALL", "opt"])
        errors = validate_package.check_root_members(
            base + ["opt"], spec, state)
        self.assertTrue(any("root-level payload file 'opt'" in e
                            for e in errors), errors)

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

    def test_sticky_world_writable_only_for_tmp_pattern(self):
        payload = {"modes": [("usr/bin", 0o1777, "dir"),
                             ("etc/cron.d", 0o1777, "dir"),
                             ("tmp", 0o1777, "dir"),
                             ("var/tmp", 0o1777, "dir"),
                             ("var/tmp/foo", 0o1777, "dir")],
                   "special": []}
        errors = validate_package.unsafe_mode_entries(
            payload, "foo-bin", "foo-bin")
        self.assertEqual(len(errors), 3, errors)
        self.assertTrue(any("world-writable dir usr/bin" in e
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
                # validate-package additionally binds depends/optdepends/
                # groups/backup; every shared key must agree exactly.
                for key, value in expected.items():
                    self.assertEqual(actual[key], value,
                                     f"{pkgbase}/{pkgname} {key}")
                for key in ("depends", "optdepends", "groups", "backup"):
                    self.assertIn(key, actual)

    def test_real_catalog_shapes_pass_bound_metadata_check(self):
        """All catalog packages, metadata as declared, must pass."""
        scripts = Path(__file__).resolve().parents[1]
        packages = sorted(
            folder for folder in (scripts.parent / "packages").iterdir()
            if (folder / ".SRCINFO").is_file())
        self.assertGreaterEqual(len(packages), 32)
        for folder in packages:
            parsed = validate_package.catalog_srcinfo(folder.name)
            for pkgname in parsed["packages"]:
                spec = validate_package.srcinfo_spec(parsed, pkgname)
                arch = "x86_64" if "x86_64" in spec["arch"] else "any"
                spec = validate_package.srcinfo_spec(
                    parsed, pkgname, arch=arch)
                metadata = {
                    "pkgbase": [spec["pkgbase"]], "pkgname": [pkgname],
                    "pkgver": [spec["version"]], "arch": [arch],
                    "depend": spec["depends"],
                    "optdepend": spec["optdepends"],
                    "group": spec["groups"], "backup": spec["backup"],
                    "provides": spec["relations"]["provides"],
                    "conflict": spec["relations"]["conflicts"],
                    "replaces": spec["relations"]["replaces"],
                }
                filename = (f"{pkgname}-{spec['pkgver']}-{spec['pkgrel']}"
                            f"-{arch}.pkg.tar.zst")
                errors = validate_package.check_artifact_against_spec(
                    metadata, spec, filename, payload_files=[])
                self.assertEqual(errors, [], f"{folder.name}/{pkgname}")
        # Spot-check the bound data is really the catalog's.
        pacz = validate_package.srcinfo_spec(
            validate_package.catalog_srcinfo("pacz-bin"), "pacz-bin")
        self.assertEqual(pacz["backup"], ["etc/pacz.conf"])
        gui = validate_package.srcinfo_spec(
            validate_package.catalog_srcinfo("omniroute-rust-gui"),
            "omniroute-rust-gui", arch="x86_64")
        self.assertIn("omniroute-rust=1.2.3-31", gui["depends"])
        versions = validate_package.own_package_versions()
        self.assertEqual(versions["omniroute-rust"], "1.2.3-31")
        self.assertGreaterEqual(len(versions), 32)



class SplitAndEpochTests(unittest.TestCase):
    """B3 split override semantics, B5 epoch=0."""

    SPLIT = """pkgbase = foo
\tpkgver = 1.0
\tpkgrel = 1
\tarch = x86_64
\tdepends = a
\tdepends = b

pkgname = foo
\tdepends = c

pkgname = foo-tools
"""

    def metadata(self, pkgname, depend):
        return {"pkgbase": ["foo"], "pkgname": [pkgname],
                "pkgver": ["1.0-1"], "arch": ["x86_64"],
                "depend": depend}

    def test_per_package_depends_override_replaces_global(self):
        parsed = validate_package.parse_srcinfo(self.SPLIT)
        spec = validate_package.srcinfo_spec(parsed, "foo", arch="x86_64")
        self.assertEqual(spec["depends"], ["c"])
        errors = validate_package.check_artifact_against_spec(
            self.metadata("foo", ["c"]), spec,
            "foo-1.0-1-x86_64.pkg.tar.zst")
        self.assertEqual(errors, [])
        # The non-overriding member still ships the global depends.
        spec = validate_package.srcinfo_spec(
            parsed, "foo-tools", arch="x86_64")
        self.assertEqual(spec["depends"], ["a", "b"])
        errors = validate_package.check_artifact_against_spec(
            self.metadata("foo-tools", ["a", "b"]), spec,
            "foo-tools-1.0-1-x86_64.pkg.tar.zst")
        self.assertEqual(errors, [])
        # Dropping the override depend is still caught.
        spec = validate_package.srcinfo_spec(parsed, "foo", arch="x86_64")
        errors = validate_package.check_artifact_against_spec(
            self.metadata("foo", []), spec, "foo-1.0-1-x86_64.pkg.tar.zst")
        self.assertTrue(any("declared depends 'c'" in e for e in errors))

    def test_epoch_zero_omitted_from_version(self):
        parsed = validate_package.parse_srcinfo(
            "pkgbase = foo\n\tpkgver = 1.0\n\tpkgrel = 1\n"
            "\tepoch = 0\n\tarch = x86_64\n\npkgname = foo\n")
        spec = validate_package.srcinfo_spec(parsed, "foo", arch="x86_64")
        self.assertEqual(spec["version"], "1.0-1")
        errors = validate_package.check_artifact_against_spec(
            self.metadata("foo", []), spec, "foo-1.0-1-x86_64.pkg.tar.zst")
        self.assertEqual(errors, [])

    def test_soname_version_charset(self):
        self.assertIsNotNone(
            validate_package.SONAME_PROVIDES.fullmatch("libfoo.so=1~rc1-64"))


if __name__ == "__main__":
    unittest.main()
