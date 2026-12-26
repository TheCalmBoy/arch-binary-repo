"""Inspect an AppImage's AppDir without executing it or --appimage-extract.

STATUS: orphaned.  No intake, router or workflow caller exists in the
tree (only its unit test), even though AppImage is a selectable artifact
tier elsewhere -- so this evidence currently reaches neither the
deterministic gate nor the LLM.  Wiring it into package-intake evidence
is F6-owned; until then its existence is not coverage.  The summary is
partial-evidence shaped (``partial``/``*_truncated``/``unsafe_members``)
so that wiring can propagate incompleteness instead of letting one
hostile member or a >1MiB listing veto all evidence.
"""
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

LISTING_LIMIT = 1024 * 1024
MEMBER_READ_LIMIT = 4 * 1024
LISTING_TIMEOUT = 60
MEMBER_READ_TIMEOUT = 20
APPDIR_TOP_CAP = 40
ICON_CAP = 20
EXECUTABLE_CAP = 20
LIBRARY_CAP = 40
UNSAFE_SAMPLE_CAP = 10
SQUASHFS_ROOT = "squashfs-root"
DESKTOP_FIELDS = ("Name", "Exec", "Icon", "Categories")
LONG_LISTING = re.compile(r"^(?P<mode>[-dlcbps][rwxStTs-]{9})\s")
BUNDLED_LIBRARY = re.compile(r"\.so(?:\.|$)")
# Exact unsquashfs banner lines only; a member whose name merely
# contains these phrases is a member, not a banner.
BANNER = re.compile(
    r"^(parallel unsquashfs:.*|\d+ inodes \(\d+ blocks\) to write|"
    r"filesystem on .*|squashfs filesystem.*)$", re.IGNORECASE)


def _kill_group(process):
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        if process.poll() is None:
            process.kill()


def bounded_command_output(args, limit, timeout_seconds=20):
    """Run a command; return at most `limit` bytes of stdout + truncation flag.

    Reads one byte past the limit so exactly-at-limit output is complete,
    not truncated.  The whole process group is killed on timeout/overflow.
    """
    process = subprocess.Popen(args, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True)
    output = bytearray()
    deadline = time.monotonic() + timeout_seconds
    try:
        while len(output) <= limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                raise TimeoutError(f"AppDir inspection timed out: {args[0]}")
            chunk = os.read(process.stdout.fileno(),
                            min(4096, limit + 1 - len(output)))
            if not chunk:
                break
            output.extend(chunk)
    except BaseException:
        _kill_group(process)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_group(process)
        raise
    finally:
        process.stdout.close()
    truncated = len(output) > limit
    if truncated:
        del output[limit:]
        newline = output.rfind(b"\n")
        if newline != -1:
            del output[newline + 1:]
    if process.poll() is None:
        _kill_group(process)
    try:
        status = process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        status = process.wait(timeout=5)
    if status != 0 and not truncated:
        error = subprocess.CalledProcessError(status, args)
        try:
            tail = process.stderr.read() if process.stderr else b""
        except (OSError, ValueError):
            tail = b""
        error.stderr_tail = tail.decode("utf-8", errors="replace")[-500:].strip()
        raise error
    return output.decode("utf-8", errors="replace"), truncated


def normalize_member(raw_name):
    """Map an unsquashfs listing line to an AppDir-relative member path."""
    path = raw_name.strip()
    if path.startswith("/"):
        raise ValueError(f"unsafe AppDir member path: {path}")
    while path.startswith("./"):
        path = path[2:]
    if path == SQUASHFS_ROOT:
        return ""
    if path.startswith(SQUASHFS_ROOT + "/"):
        path = path[len(SQUASHFS_ROOT) + 1:]
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"unsafe AppDir member path: {raw_name.strip()}")
    return "/".join(parts)


def parse_unsquashfs_listing(text, partial=False):
    """Parse `unsquashfs -l` (or -ll) output into AppDir members.

    Banner lines are matched exactly and only before the first member.
    With ``partial=True`` unsafe members are collected on the returned
    list's ``unsafe`` attribute instead of aborting the inventory.
    """
    entries, seen, unsafe = [], set(), []
    seen_member = False
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        if not seen_member and BANNER.match(stripped):
            continue
        regular = None
        match = LONG_LISTING.match(line)
        if match:
            regular = match.group("mode").startswith("-")
            columns = line.split(None, 5)
            if len(columns) < 6:
                continue
            line = columns[5]
            # Symlink listings append " -> target"; the member is the path.
            line = line.split(" -> ", 1)[0]
        try:
            path = normalize_member(line)
        except ValueError:
            if not partial:
                raise
            unsafe.append(line.strip()[:200])
            seen_member = True
            continue
        seen_member = True
        if not path or path in seen:
            continue
        seen.add(path)
        entries.append({"path": path, "regular": regular})
    if partial:
        entries = _Entries(entries, unsafe)
    return entries


class _Entries(list):
    """Member list carrying unsafe members skipped in partial mode."""

    def __init__(self, items, unsafe):
        super().__init__(items)
        self.unsafe = unsafe


def parse_desktop_entry(text):
    """Read the packaging-relevant keys from the [Desktop Entry] group."""
    fields = {"Name": "", "Exec": "", "Icon": "", "Categories": []}
    in_group = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_group = stripped == "[Desktop Entry]"
            continue
        if not in_group or "=" not in stripped or stripped.startswith("#"):
            continue
        key, _, value = stripped.partition("=")
        key, value = key.strip(), value.strip()
        if key not in DESKTOP_FIELDS or fields[key]:
            continue
        fields[key] = [item for item in value.split(";") if item] if key == "Categories" else value
    return fields


def select_desktop_entry(paths):
    """Prefer an AppDir-root .desktop file, then the applications directory."""
    candidates = [path for path in paths if path.endswith(".desktop") and
                  (path.startswith("usr/share/applications/") or "/" not in path)]
    return min(candidates, key=lambda path: (path.count("/"), path), default="")


def _capped(values, cap):
    values = sorted(values)
    return values[:cap], len(values), len(values) > cap


def summarize_appdir(member_lines, desktop_text="", apprun_text="",
                     truncated=False, partial=False,
                     desktop_read=None, apprun_read=None):
    """Describe an AppDir inventory without trusting or executing it.

    With ``partial=True`` truncation/unsafe members yield a partial
    summary with explicit flags; the default keeps the historical
    fail-closed raise.
    """
    if truncated and not partial:
        raise ValueError("AppDir file list exceeded the inspection limit")
    entries = parse_unsquashfs_listing("\n".join(member_lines), partial=partial)
    unsafe = getattr(entries, "unsafe", [])
    paths = [entry["path"] for entry in entries]
    directories = {entry["path"] for entry in entries if entry["regular"] is False}
    for path in paths:
        parts = path.split("/")
        directories.update("/".join(parts[:index]) for index in range(1, len(parts)))
    files = [path for path in paths if path not in directories]
    desktop_entry = select_desktop_entry(paths)
    apprun_present = "AppRun" in paths
    nested_apprun = sorted(path for path in paths
                           if path != "AppRun" and path.split("/")[-1] == "AppRun")
    executables = sorted(
        path for path in files
        if "/" not in path and not path.startswith(".") and not Path(path).suffix
    )
    usr_bin = sorted(path for path in files
                     if path.startswith("usr/bin/") and path.count("/") == 2)
    icons = sorted(path for path in files if path.startswith("usr/share/icons/") or
                   ("/" not in path and path.lower().endswith(".png")))
    root_icons = sorted(path for path in files if "/" not in path and
                        path.lower().endswith((".png", ".svg", ".xpm")))
    libraries = sorted(path for path in files if BUNDLED_LIBRARY.search(Path(path).name))
    top, top_count, top_truncated = _capped(
        {path.split("/")[0] for path in paths}, APPDIR_TOP_CAP)
    shown_icons, icon_count, icon_truncated = _capped(icons, ICON_CAP)
    shown_exec, exec_count, exec_truncated = _capped(executables, EXECUTABLE_CAP)
    shown_usr_bin, usr_bin_count, usr_bin_truncated = _capped(usr_bin, EXECUTABLE_CAP)
    shown_libs, lib_count, lib_truncated = _capped(libraries, LIBRARY_CAP)
    return {
        "member_count": len(files),
        "total_member_count": len(paths),
        "partial": bool(truncated or unsafe),
        "listing_truncated": bool(truncated),
        "unsafe_member_count": len(unsafe),
        "unsafe_members": unsafe[:UNSAFE_SAMPLE_CAP],
        "appdir_top": top,
        "appdir_top_count": top_count,
        "appdir_top_truncated": top_truncated,
        "desktop_entry": desktop_entry,
        "desktop_fields": parse_desktop_entry(desktop_text),
        "desktop_read": desktop_read or {
            "present": bool(desktop_entry), "read": bool(desktop_text),
            "truncated": False, "error": ""},
        "icons": shown_icons,
        "icons_count": icon_count,
        "icons_truncated": icon_truncated,
        "root_icons": root_icons,
        "dir_icon_present": ".DirIcon" in paths,
        "apprun": {
            "path": "AppRun" if apprun_present else "",
            "present": apprun_present,
            "script": apprun_text.lstrip().startswith("#!"),
        },
        "nested_apprun": nested_apprun[:UNSAFE_SAMPLE_CAP],
        "apprun_read": apprun_read or {
            "present": apprun_present, "read": bool(apprun_text),
            "truncated": False, "error": ""},
        "executables": shown_exec,
        "executables_count": exec_count,
        "executables_truncated": exec_truncated,
        "usr_bin_executables": shown_usr_bin,
        "usr_bin_executables_count": usr_bin_count,
        "usr_bin_executables_truncated": usr_bin_truncated,
        "bundled_libraries": shown_libs,
        "bundled_libraries_count": lib_count,
        "bundled_libraries_truncated": lib_truncated,
        "looks_like_electron": (
            any(path == "resources/app.asar"
                or path.endswith("/resources/app.asar") for path in paths)
            or any(Path(path).name == "chrome-sandbox" for path in paths)),
        "type_known": any(entry["regular"] is not None for entry in entries),
    }


def read_member_evidence(unsquashfs, archive, member):
    """Read one member; (text, {present, read, truncated, error})."""
    evidence = {"present": bool(member), "read": False,
                "truncated": False, "error": ""}
    if not member:
        return "", evidence
    if member.startswith("-"):
        evidence["error"] = "member name starts with '-'; refusing option-like path"
        return "", evidence
    archive_arg = str(archive)
    if archive_arg.startswith("-"):
        archive_arg = "./" + archive_arg
    try:
        text, truncated = bounded_command_output(
            [unsquashfs, "-cat", archive_arg, member],
            MEMBER_READ_LIMIT, MEMBER_READ_TIMEOUT)
    except (OSError, subprocess.SubprocessError, TimeoutError) as error:
        evidence["error"] = (getattr(error, "stderr_tail", "")
                             or str(error))[:500]
        return "", evidence
    evidence["read"] = True
    evidence["truncated"] = truncated
    return text, evidence


def read_member(unsquashfs, archive, member):
    """Read one AppDir member with `unsquashfs -cat`, never extracting."""
    return read_member_evidence(unsquashfs, archive, member)[0]


def _empty_summary():
    return summarize_appdir([], partial=True)


def inspect_appimage(archive_path):
    """Inspect an AppImage through unsquashfs; the payload is never run.

    Oversized listings and unsafe members return partial evidence with
    flags; only a missing tool / unreadable archive is unavailable, and
    even then the summary shape is the same.
    """
    archive = Path(archive_path)
    if not archive.is_file():
        raise ValueError(f"AppImage path is not a regular file: {archive_path}")
    unsquashfs = shutil.which("unsquashfs")
    if not unsquashfs:
        return {"available": False, "partial": True,
                "reason": "unsquashfs is not installed; AppDir inspection skipped",
                **_empty_summary()}
    archive_arg = str(archive)
    if archive_arg.startswith("-"):
        archive_arg = "./" + archive_arg
    try:
        listing, truncated = bounded_command_output(
            [unsquashfs, "-l", archive_arg], LISTING_LIMIT, LISTING_TIMEOUT)
    except (OSError, subprocess.SubprocessError, TimeoutError) as error:
        detail = getattr(error, "stderr_tail", "") or str(error)
        return {"available": False, "partial": True,
                "reason": f"AppDir listing failed: {detail}"[:500],
                **_empty_summary()}
    entries = parse_unsquashfs_listing(listing, partial=True)
    paths = [entry["path"] for entry in entries]
    desktop_text, desktop_read = read_member_evidence(
        unsquashfs, archive, select_desktop_entry(paths))
    apprun_text, apprun_read = read_member_evidence(
        unsquashfs, archive, "AppRun" if "AppRun" in paths else "")
    summary = summarize_appdir(
        listing.splitlines(), desktop_text=desktop_text,
        apprun_text=apprun_text, truncated=truncated, partial=True,
        desktop_read=desktop_read, apprun_read=apprun_read)
    partial = bool(summary["partial"]
                   or (desktop_read["present"] and not desktop_read["read"])
                   or desktop_read["truncated"] or apprun_read["truncated"])
    return {"available": True, "reason": "", **summary, "partial": partial}


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: inspect-appimage.py <file.AppImage>")
    try:
        result = inspect_appimage(sys.argv[1])
    except (OSError, ValueError, subprocess.SubprocessError, TimeoutError) as error:
        raise SystemExit(f"could not inspect AppImage: {error}") from error
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
