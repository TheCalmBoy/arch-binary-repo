import contextlib
import importlib.util
import io
import json
import os
import platform
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "inspect-elf.py"
SPEC = importlib.util.spec_from_file_location("inspect_elf", MODULE_PATH)
inspect_elf_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = inspect_elf_module
SPEC.loader.exec_module(inspect_elf_module)
parse_readelf_header = inspect_elf_module.parse_readelf_header
parse_readelf_dynamic = inspect_elf_module.parse_readelf_dynamic
is_stripped = inspect_elf_module.is_stripped
inspect_elf = inspect_elf_module.inspect_elf
summarize_payload = inspect_elf_module.summarize_payload
PUBLIC_KEYS = inspect_elf_module.PUBLIC_KEYS

HAS_READELF = shutil.which("readelf") is not None
REAL_BINARY = Path("/usr/bin/python3")
ARCH = {"x86_64": "x86_64", "aarch64": "aarch64", "i686": "i386"}.get(platform.machine(), platform.machine())

HEADER_DYNAMIC = """ELF Header:
  Magic:   7f 45 4c 46 02 01 01 00 00 00 00 00 00 00 00 00
  Class:                             ELF64
  Data:                              2's complement, little endian
  Version:                           1 (current)
  OS/ABI:                            UNIX - System V
  ABI Version:                       0
  Type:                              DYN (Position-Independent Executable file)
  Machine:                           Advanced Micro Devices X86-64
  Version:                           0x1
  Entry point address:               0x1b040
  Start of program headers:          64 (bytes into file)
  Start of section headers:          1553464 (bytes into file)
  Flags:                             0x0
  Size of this header:               64 (bytes)
  Size of program headers:           56 (bytes)
  Number of program headers:         13
  Size of section headers:           64 (bytes)
  Number of section headers:         29
  Section header string table index: 28

Program Headers:
  Type           Offset   VirtAddr           PhysAddr           FileSiz  MemSiz   Flg Align
  PHDR           0x000040 0x0000000000000040 0x0000000000000040 0x0002d8 0x0002d8 R   0x8
  INTERP         0x000318 0x0000000000000318 0x0000000000000318 0x00001c 0x00001c R   0x1
      [Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]
  LOAD           0x000000 0x0000000000000000 0x0000000000000000 0x0006f0 0x0006f0 R   0x1000
  DYNAMIC        0x002db8 0x0000000000003db8 0x0000000000003db8 0x0001f0 0x0001f0 RW  0x8
"""

HEADER_STATIC = """ELF Header:
  Magic:   7f 45 4c 46 02 01 01 00 00 00 00 00 00 00 00 00
  Class:                             ELF64
  Type:                              EXEC (Executable file)
  Machine:                           AArch64
  Version:                           0x1
  Entry point address:               0x400000
"""

DYNAMIC_BUNDLED = """Dynamic section at offset 0x2db8 contains 28 entries:
  Tag        Type                         Name/Value
 0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]
 0x0000000000000001 (NEEDED)             Shared library: [libgcc_s.so.1]
 0x0000000000000001 (NEEDED)             Shared library: [libvendor.so.3]
 0x000000000000000c (INIT)               0x1000
 0x000000000000000d (FINI)               0x13c0
 0x000000000000000e (SONAME)             Library soname: [libapp.so.1]
 0x000000000000001d (RUNPATH)            Library runpath: [$ORIGIN/../lib:/opt/app/lib]
 0x0000000000000000 (NULL)               0x0
"""

DYNAMIC_RPATH = """Dynamic section at offset 0x1f0 contains 12 entries:
  Tag        Type                         Name/Value
 0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]
 0x000000000000000f (RPATH)              Library rpath: [/opt/vendor/lib]
 0x0000000000000000 (NULL)               0x0
"""

SECTIONS_UNSTRIPPED = """There are 30 section headers, starting at offset 0x17b5c0:

Section Headers:
  [Nr] Name              Type            Address          Off    Size   ES Flg Lk Inf Al
  [ 0]                   NULL            0000000000000000 000000 000000 00      0   0  0
  [ 1] .note.gnu.build-id NOTE            0000000000000318 000318 000024 00   A  0   0  4
  [ 2] .interp           PROGBITS        000000000000033c 00033c 00001c 00   A  0   0  1
  [27] .comment          PROGBITS        0000000000000000 017b201 00004d 01  MS  0   0  1
  [28] .symtab           SYMTAB          0000000000000000 017b260 003270 18     29 412  8
  [29] .strtab           STRTAB          0000000000000000 017e4d0 001a4a 00      0   0  1
Key to Flags:
  W (write), A (alloc), X (execute), M (merge), S (strings), I (info)
"""

SECTIONS_STRIPPED = """There are 28 section headers, starting at offset 0x17b5c0:

Section Headers:
  [Nr] Name              Type            Address          Off    Size   ES Flg Lk Inf Al
  [ 0]                   NULL            0000000000000000 000000 000000 00      0   0  0
  [ 1] .note.gnu.build-id NOTE            0000000000000318 000318 000024 00   A  0   0  4
  [27] .shstrtab         STRTAB          0000000000000000 017b4c0 000105 00      0   0  1
Key to Flags:
  W (write), A (alloc), X (execute), M (merge), S (strings), I (info)
"""


def fake_elf(elf_type=2, machine=62):
    """Minimal ELF64 header: enough for magic detection, never executed."""
    identity = b"\x7fELF" + bytes([2, 1, 1, 0]) + bytes(8)
    return identity + struct.pack("<HHIQQQIHHHHHH", elf_type, machine, 1, 0, 0, 0, 0, 64, 56, 0, 64, 0, 0)


def write_payload(root, members):
    for relative, content in members.items():
        path = Path(root) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


class ReadelfParserTests(unittest.TestCase):
    def test_header_reports_arch_class_type_and_interpreter(self):
        result = parse_readelf_header(HEADER_DYNAMIC)

        self.assertEqual(result["arch"], "x86_64")
        self.assertEqual(result["machine"], "Advanced Micro Devices X86-64")
        self.assertEqual(result["elf_class"], "ELF64")
        self.assertEqual(result["type"], "ET_DYN")
        self.assertEqual(result["interpreter"], "/lib64/ld-linux-x86-64.so.2")

    def test_header_handles_static_binary_without_interpreter(self):
        result = parse_readelf_header(HEADER_STATIC)

        self.assertEqual(result["arch"], "aarch64")
        self.assertEqual(result["type"], "ET_EXEC")
        self.assertIsNone(result["interpreter"])

    def test_header_tolerates_empty_text(self):
        result = parse_readelf_header("")

        self.assertIsNone(result["arch"])
        self.assertIsNone(result["machine"])
        self.assertIsNone(result["type"])
        self.assertIsNone(result["interpreter"])

    def test_dynamic_lists_needed_soname_and_runpath(self):
        result = parse_readelf_dynamic(DYNAMIC_BUNDLED)

        self.assertEqual(result["needed"], ["libc.so.6", "libgcc_s.so.1", "libvendor.so.3"])
        self.assertEqual(result["soname"], "libapp.so.1")
        self.assertEqual(result["runpath"], "$ORIGIN/../lib:/opt/app/lib")
        self.assertIsNone(result["rpath"])

    def test_dynamic_reads_rpath(self):
        result = parse_readelf_dynamic(DYNAMIC_RPATH)

        self.assertEqual(result["needed"], ["libc.so.6"])
        self.assertEqual(result["rpath"], "/opt/vendor/lib")
        self.assertIsNone(result["runpath"])
        self.assertIsNone(result["soname"])

    def test_dynamic_handles_missing_dynamic_section(self):
        result = parse_readelf_dynamic("There is no dynamic section in this file.\n")

        self.assertEqual(result["needed"], [])
        self.assertIsNone(result["soname"])
        self.assertIsNone(result["rpath"])
        self.assertIsNone(result["runpath"])

    def test_stripped_detects_absent_symtab(self):
        self.assertTrue(is_stripped(SECTIONS_STRIPPED))
        self.assertFalse(is_stripped(SECTIONS_UNSTRIPPED))


class PayloadSummaryTests(unittest.TestCase):
    def test_detects_elf_by_magic_bytes_not_extension(self):
        with tempfile.TemporaryDirectory() as root:
            write_payload(root, {
                "usr/bin/app.dat": fake_elf(elf_type=2),
                "usr/lib/libfake.so": b"this is a text file, not an ELF object\n",
            })
            with mock.patch.object(inspect_elf_module, "readelf_command", lambda: None):
                result = summarize_payload(root)

        self.assertEqual(result["elf_count"], 1)
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"], "readelf not installed")
        self.assertEqual(result["unreadable"], [])

    def test_classifies_bundled_system_and_unresolved_libraries(self):
        details = {
            "usr/bin/app": {"type": "ET_EXEC", "arch": "x86_64", "interpreter": None, "soname": None,
                            "needed": ["libc.so.6", "libbar.so.2", "libfoo.so.1"]},
            "usr/lib/libbar.so.2": {"type": "ET_DYN", "arch": "x86_64",
                                    "interpreter": None, "soname": "libbar.so.2", "needed": ["libc.so.6"]},
            "opt/vendor/lib/libfoo.so.1": {"type": "ET_DYN", "arch": "x86_64",
                                           "interpreter": None, "soname": "libfoo.so.1", "needed": ["libc.so.6"]},
        }
        with tempfile.TemporaryDirectory() as root:
            write_payload(root, {
                "usr/bin/app": fake_elf(elf_type=2),
                "usr/lib/libbar.so.2": fake_elf(elf_type=3),
                "opt/vendor/lib/libfoo.so.1": fake_elf(elf_type=3),
            })
            with mock.patch.object(inspect_elf_module, "readelf_command", lambda: "/usr/bin/readelf"), \
                    mock.patch.object(inspect_elf_module, "inspect_elf_detail", lambda path: details[str(path.relative_to(root))]):
                result = summarize_payload(root)

        self.assertEqual(result["elf_count"], 3)
        self.assertEqual([item["path"] for item in result["binaries"]], ["usr/bin/app"])
        self.assertEqual(result["bundled_libraries"], [{"path": "opt/vendor/lib/libfoo.so.1", "soname": "libfoo.so.1"}])
        self.assertEqual(result["system_libraries"], [{"path": "usr/lib/libbar.so.2", "soname": "libbar.so.2"}])
        self.assertEqual(result["needed"], ["libbar.so.2", "libc.so.6", "libfoo.so.1"])
        self.assertEqual(result["unresolved"], ["libc.so.6"])
        self.assertFalse(result["truncated"])

    def test_reads_listed_relative_paths_only(self):
        with tempfile.TemporaryDirectory() as root:
            write_payload(root, {
                "usr/bin/app": fake_elf(elf_type=2),
                "usr/bin/ignored": fake_elf(elf_type=2),
            })
            with mock.patch.object(inspect_elf_module, "readelf_command", lambda: None):
                result = summarize_payload(root, paths=["./usr/bin/app"])

        self.assertEqual(result["elf_count"], 1)

    def test_rejects_absolute_and_parent_relative_paths(self):
        with tempfile.TemporaryDirectory() as root:
            for member in ("../outside", "/etc/passwd", "usr/../../outside", "usr/bin/../../etc/shadow"):
                with self.assertRaisesRegex(ValueError, "unsafe payload path"):
                    summarize_payload(root, paths=[member])

    def test_caps_inventory_lists(self):
        needed = [f"lib{i}.so" for i in range(70)]
        with tempfile.TemporaryDirectory() as root:
            write_payload(root, {"usr/bin/app": fake_elf(elf_type=2)})
            with mock.patch.object(inspect_elf_module, "readelf_command", lambda: "/usr/bin/readelf"), \
                    mock.patch.object(inspect_elf_module, "inspect_elf_detail",
                                      lambda path: {"type": "ET_EXEC", "arch": "x86_64", "interpreter": None,
                                                    "soname": None, "needed": needed}):
                result = summarize_payload(root)

        self.assertEqual(len(result["needed"]), 64)
        self.assertEqual(len(result["unresolved"]), 64)
        self.assertTrue(result["truncated"])

    def test_reports_missing_payload_root(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "payload root does not exist"):
                summarize_payload(Path(root) / "absent")


class InspectElfTests(unittest.TestCase):
    def test_returns_unavailable_dict_without_readelf(self):
        with mock.patch.object(inspect_elf_module, "readelf_command", lambda: None):
            result = inspect_elf("/usr/bin/python3")

        self.assertEqual(result, {"available": False, "reason": "readelf not installed"})

    def test_rejects_non_elf_input(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "payload.txt"
            path.write_bytes(b"#!/bin/sh\necho hello\n")
            with mock.patch.object(inspect_elf_module, "readelf_command", lambda: "/usr/bin/readelf"):
                with self.assertRaisesRegex(ValueError, "not an ELF file"):
                    inspect_elf(path)

    @unittest.skipUnless(HAS_READELF and REAL_BINARY.exists(), "needs readelf and /usr/bin/python3")
    def test_inspects_real_binary_without_executing_it(self):
        result = inspect_elf(REAL_BINARY)

        self.assertEqual(set(result), set(PUBLIC_KEYS))
        self.assertEqual(result["arch"], ARCH)
        self.assertGreater(result["size"], 0)
        self.assertIn("libc.so.6", result["needed"])
        self.assertIsInstance(result["stripped"], bool)
        self.assertTrue(result["interpreter"] is None or result["interpreter"].startswith("/"))

    @unittest.skipUnless(HAS_READELF and REAL_BINARY.exists(), "needs readelf and /usr/bin/python3")
    def test_summarizes_real_binary_as_payload_binary(self):
        with tempfile.TemporaryDirectory() as root:
            destination = Path(root) / "usr/bin/app"
            destination.parent.mkdir(parents=True)
            shutil.copyfile(REAL_BINARY, destination)
            result = summarize_payload(root)

        self.assertEqual(result["elf_count"], 1)
        self.assertEqual([item["path"] for item in result["binaries"]], ["usr/bin/app"])
        self.assertIn("libc.so.6", result["needed"])
        self.assertEqual(result["unreadable"], [])


class CommandLineTests(unittest.TestCase):
    def test_prints_compact_json_for_a_directory(self):
        with tempfile.TemporaryDirectory() as root:
            write_payload(root, {"usr/bin/app": fake_elf(elf_type=2)})
            buffer = io.StringIO()
            with mock.patch.object(inspect_elf_module, "readelf_command", lambda: None), \
                    contextlib.redirect_stdout(buffer):
                status = inspect_elf_module.main([root])

        self.assertEqual(status, 0)
        self.assertEqual(json.loads(buffer.getvalue())["elf_count"], 1)
        self.assertIn("\n ", buffer.getvalue())

    def test_reports_a_missing_path(self):
        with tempfile.TemporaryDirectory() as root:
            buffer = io.StringIO()
            with contextlib.redirect_stderr(buffer):
                status = inspect_elf_module.main([os.path.join(root, "absent")])

        self.assertEqual(status, 1)
        self.assertIn("payload root does not exist", buffer.getvalue())

    def test_rejects_wrong_argument_count(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(inspect_elf_module.main([]), 2)


if __name__ == "__main__":
    unittest.main()
