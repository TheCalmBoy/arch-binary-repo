"""Inventory the ELF dependencies of a prebuilt payload without running it."""
import json
import os
import re
import select
import stat
import shutil
import subprocess
import sys
import time
from pathlib import Path

MAX_LIST = 64
MAX_READELF_BYTES = 8 * 1024 * 1024
READELF_TIMEOUT_SECONDS = 15
MAX_PAYLOAD_FILES = 20000
ELF_MAGIC = b"\x7fELF"
SYSTEM_LIBRARY_PREFIXES = ("usr/lib/", "usr/lib64/")
PUBLIC_KEYS = ("path", "arch", "interpreter", "needed", "soname", "rpath", "runpath", "stripped", "size")

MACHINE_ARCH = {
    "Advanced Micro Devices X86-64": "x86_64",
    "Intel 80386": "i386",
    "AArch64": "aarch64",
    "ARM": "arm",
    "RISC-V": "riscv",
    "IBM S/390": "s390x",
    "PowerPC64": "ppc64",
    "LoongArch": "loongarch64",
    "MIPS R3000": "mips",
}
ELF_TYPES = {"EXEC": "ET_EXEC", "DYN": "ET_DYN", "REL": "ET_REL", "CORE": "ET_CORE", "NONE": "ET_NONE"}

HEADER_FIELD = re.compile(r"^\s*(Class|Type|Machine):\s+(.+?)\s*$", re.MULTILINE)
INTERPRETER = re.compile(r"\[Requesting program interpreter:\s*([^\]]+?)\s*\]")
DYNAMIC_TAG = re.compile(r"\((NEEDED|SONAME|RPATH|RUNPATH)\)\s*(.*)$")
SECTION_ROW = re.compile(r"^\s*\[\s*\d+\]\s+(\S+)", re.MULTILINE)


def readelf_command():
    return shutil.which("readelf")


def _terminate(process):
    if process.poll() is None:
        process.kill()
    status = process.wait()
    if process.stdout is not None and not process.stdout.closed:
        process.stdout.close()
    return status


def bounded_command_output(args, limit, timeout_seconds=READELF_TIMEOUT_SECONDS):
    """Run a command, keeping at most `limit` bytes of stdout and never blocking past the deadline."""
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    stream = process.stdout
    if stream is None:
        _terminate(process)
        raise ValueError("subprocess stdout pipe unavailable")
    chunks, total, truncated = [], 0, False
    deadline = time.monotonic() + timeout_seconds
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
                raise TimeoutError(f"command timed out: {Path(args[0]).name}")
            # Read one byte past the limit so output of exactly `limit`
            # bytes (complete) is not misreported as truncated.
            chunk = os.read(stream.fileno(), min(65536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                truncated = True
                break
    except BaseException:
        _terminate(process)
        raise
    status = _terminate(process)
    return b"".join(chunks)[:limit].decode("utf-8", errors="replace"), truncated, status


def readelf_text(path):
    command = readelf_command()
    if command is None:
        raise ValueError("readelf not installed")
    target = str(Path(path).absolute())
    text, truncated, status = bounded_command_output([command, "-W", "-h", "-d", "-S", "-l", target], MAX_READELF_BYTES)
    if truncated:
        raise ValueError(f"readelf output exceeded the inspection limit: {path}")
    if status != 0:
        raise ValueError(f"readelf could not inspect: {path}")
    return text


def _field(text, name):
    for match in HEADER_FIELD.finditer(text):
        if match.group(1) == name:
            return match.group(2)
    return None


def _architecture(machine, elf_class):
    if machine:
        if machine in MACHINE_ARCH:
            return MACHINE_ARCH[machine]
        slug = re.sub(r"[^a-z0-9]+", "_", machine.lower()).strip("_")
        if slug:
            return slug
    if elf_class:
        return elf_class.lower()
    return None


def parse_readelf_header(text):
    machine = _field(text, "Machine")
    elf_class = _field(text, "Class")
    raw_type = _field(text, "Type") or ""
    kind = raw_type.split("(")[0].strip()
    interpreter = INTERPRETER.search(text)
    return {
        "arch": _architecture(machine, elf_class),
        "machine": machine,
        "elf_class": elf_class,
        "type": ELF_TYPES.get(kind, kind or None),
        "interpreter": interpreter.group(1) if interpreter else None,
    }


def parse_readelf_dynamic(text):
    needed, sonames, rpath, runpath = [], [], [], []
    for line in text.splitlines():
        match = DYNAMIC_TAG.search(line)
        if not match:
            continue
        body = match.group(2)
        start, end = body.rfind("["), body.rfind("]")
        if start < 0 or end < start:
            continue
        value = body[start + 1:end].strip()
        if not value:
            continue
        if match.group(1) == "NEEDED":
            if value not in needed:
                needed.append(value)
        elif match.group(1) == "SONAME":
            if value not in sonames:
                sonames.append(value)
        elif match.group(1) == "RPATH":
            rpath.append(value)
        else:
            runpath.append(value)
    return {
        "needed": needed[:MAX_LIST],
        "needed_truncated": len(needed) > MAX_LIST,
        "soname": sonames[0] if sonames else None,
        "rpath": ":".join(rpath) if rpath else None,
        "runpath": ":".join(runpath) if runpath else None,
    }


def is_stripped(readelf_sections_text):
    return ".symtab" not in set(SECTION_ROW.findall(readelf_sections_text))


def looks_like_elf(path):
    # Regular files only (a symlink to one is fine; payload members are
    # symlink-filtered before this): opening a FIFO/device from a hostile
    # payload would block the inspection forever.
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"not a regular file: {path}")
    with open(path, "rb") as file:
        return file.read(len(ELF_MAGIC)) == ELF_MAGIC


def inspect_elf_detail(path):
    if not looks_like_elf(path):
        raise ValueError(f"not an ELF file: {path}")
    text = readelf_text(path)
    header, dynamic = parse_readelf_header(text), parse_readelf_dynamic(text)
    return {
        "path": str(path),
        "arch": header["arch"],
        "interpreter": header["interpreter"],
        "needed": dynamic["needed"][:MAX_LIST],
        "needed_truncated": dynamic["needed_truncated"],
        "soname": dynamic["soname"],
        "rpath": dynamic["rpath"],
        "runpath": dynamic["runpath"],
        "stripped": is_stripped(text),
        "size": Path(path).stat().st_size,
        "type": header["type"],
        "elf_class": header["elf_class"],
        "machine": header["machine"],
    }


def inspect_elf(path):
    if readelf_command() is None:
        return {"available": False, "reason": "readelf not installed"}
    detail = inspect_elf_detail(path)
    return {key: detail[key] for key in PUBLIC_KEYS}


def _relative_member(member):
    text = str(member).strip()
    if not text:
        return None
    if text.startswith("/"):
        raise ValueError(f"unsafe payload path: {member}")
    cleaned = text[2:] if text.startswith("./") else text
    parts = [part for part in cleaned.split("/") if part not in {"", "."}]
    if ".." in parts:
        raise ValueError(f"unsafe payload path: {member}")
    if not parts or cleaned.endswith("/"):
        return None
    return "/".join(parts)


def _collect_members(base, paths):
    """(members, capped, skipped): regular files only, cap reported honestly."""
    members, skipped = [], []
    if paths is None:
        if not base.is_dir():
            raise ValueError(f"payload root is not a directory: {base}")
        for current, directories, files in os.walk(base):
            directories[:] = sorted(name for name in directories
                                    if not os.path.islink(os.path.join(current, name)))
            for name in sorted(files):
                absolute = os.path.join(current, name)
                relative = os.path.relpath(absolute, base)
                try:
                    info = os.lstat(absolute)
                except OSError:
                    skipped.append(relative)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    skipped.append(relative)  # symlink/FIFO/device: never opened
                    continue
                members.append((relative, Path(absolute)))
                if len(members) > MAX_PAYLOAD_FILES:
                    return members[:MAX_PAYLOAD_FILES], True, skipped
        return members, False, skipped
    for raw in paths:
        relative = _relative_member(raw)
        if relative is None:
            continue
        absolute = base / relative
        try:
            info = os.lstat(absolute)
        except OSError:
            skipped.append(relative)
            continue
        if not stat.S_ISREG(info.st_mode):
            skipped.append(relative)
            continue
        members.append((relative, absolute))
        if len(members) > MAX_PAYLOAD_FILES:
            return members[:MAX_PAYLOAD_FILES], True, skipped
    return members, False, skipped


def _capped(values):
    items = list(values)
    return items[:MAX_LIST], len(items) > MAX_LIST


def summarize_payload(root, paths=None, host_arch="x86_64"):
    base = Path(root)
    if not base.exists():
        raise ValueError(f"payload root does not exist: {base}")
    members, members_capped, skipped = _collect_members(base, paths)
    elves, unreadable = [], list(skipped)
    for relative, absolute in members:
        try:
            if looks_like_elf(absolute):
                elves.append((relative, absolute))
        except OSError:
            unreadable.append(relative)
    if readelf_command() is None:
        return {
            "available": False,
            "reason": "readelf not installed",
            "elf_count": len(elves),
            "binaries": [],
            "needed": [],
            "bundled_libraries": [],
            "system_libraries": [],
            "unresolved": [],
            "foreign_count": 0,
            "foreign_elves": [],
            "unreadable": _capped(sorted(unreadable))[0],
            "rpaths": [],
            "truncated": members_capped,
        }
    binaries, bundled, system, foreign, rpaths = [], [], [], [], []
    needed_truncated = False
    bundled_sonames, system_sonames, needed = set(), set(), set()
    for relative, absolute in elves:
        try:
            detail = inspect_elf_detail(absolute)
        except (OSError, ValueError, subprocess.SubprocessError):
            unreadable.append(relative)
            continue
        if detail["arch"] != host_arch:
            foreign.append({"path": relative, "arch": detail["arch"]})
            continue
        if detail.get("rpath") or detail.get("runpath"):
            rpaths.append({"path": relative, "rpath": detail.get("rpath"),
                           "runpath": detail.get("runpath")})
        needed_truncated = needed_truncated or bool(detail.get("needed_truncated"))
        if detail["type"] == "ET_EXEC" or (detail["type"] == "ET_DYN" and detail["interpreter"]):
            binaries.append({"path": relative, "arch": detail["arch"],
                             "interpreter": detail["interpreter"],
                             "rpath": detail.get("rpath"), "runpath": detail.get("runpath")})
        if detail["type"] == "ET_DYN" and detail["soname"]:
            entry = {"path": relative, "soname": detail["soname"]}
            if relative.startswith(SYSTEM_LIBRARY_PREFIXES):
                system.append(entry)
                system_sonames.add(detail["soname"])
            else:
                bundled.append(entry)
                bundled_sonames.add(detail["soname"])
        needed.update(detail["needed"])
    binaries_out, binaries_cut = _capped(sorted(binaries, key=lambda item: item["path"]))
    bundled_out, bundled_cut = _capped(sorted(bundled, key=lambda item: item["path"]))
    system_out, system_cut = _capped(sorted(system, key=lambda item: item["path"]))
    needed_out, needed_cut = _capped(sorted(needed))
    unresolved_out, unresolved_cut = _capped(sorted(needed - (bundled_sonames | system_sonames)))
    foreign_out, foreign_cut = _capped(sorted(foreign, key=lambda item: item["path"]))
    rpaths_out, rpaths_cut = _capped(sorted(rpaths, key=lambda item: item["path"]))
    unreadable_out, unreadable_cut = _capped(sorted(unreadable))
    return {
        "available": True,
        "host_arch": host_arch,
        "elf_count": len(elves),
        "foreign_count": len(foreign),
        "foreign_elves": foreign_out,
        "binaries": binaries_out,
        "needed": needed_out,
        "bundled_libraries": bundled_out,
        "system_libraries": system_out,
        "unresolved": unresolved_out,
        "unreadable": unreadable_out,
        "rpaths": rpaths_out,
        "truncated": any((binaries_cut, bundled_cut, system_cut, needed_cut, unresolved_cut,
                          unreadable_cut, foreign_cut, rpaths_cut, members_capped,
                          needed_truncated)),
    }


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1:
        print("usage: inspect-elf.py PATH", file=sys.stderr)
        return 2
    target = Path(arguments[0])
    try:
        result = inspect_elf(target) if target.is_file() else summarize_payload(target)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"inspect-elf: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
