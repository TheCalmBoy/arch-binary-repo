#!/usr/bin/env python3
"""Inspect an AppImage's AppDir without executing it or using --appimage-extract."""
import json
import os
import re
import select
import shutil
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
SQUASHFS_ROOT = "squashfs-root"
DESKTOP_FIELDS = ("Name", "Exec", "Icon", "Categories")
LONG_LISTING = re.compile(r"^(?P<mode>[-dlcbps][rwxStTs-]{9})\s")
BUNDLED_LIBRARY = re.compile(r"\.so(?:\.|$)")


def bounded_command_output(args, limit, timeout_seconds=20):
    """Run a command and return at most `limit` bytes of stdout plus a truncation flag."""
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    output = bytearray()
    deadline = time.monotonic() + timeout_seconds
    try:
        while len(output) < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                raise TimeoutError(f"AppDir inspection timed out: {args[0]}")
            chunk = os.read(process.stdout.fileno(), min(4096, limit - len(output)))
            if not chunk:
                break
            output.extend(chunk)
        truncated = len(output) == limit
        if process.poll() is None:
            process.kill()
        status = process.wait(timeout=5)
    except BaseException:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise
    finally:
        process.stdout.close()
    if status != 0 and not truncated:
        raise subprocess.CalledProcessError(status, args)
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


def parse_unsquashfs_listing(text):
    """Parse `unsquashfs -l` (or -ll) output into AppDir members."""
    entries, seen = [], set()
    for raw in text.splitlines():
        line = raw.rstrip()
        lowered = line.strip().lower()
        if not lowered or lowered.startswith("parallel unsquashfs") or lowered.endswith(" to write"):
            continue
        if " inodes " in lowered or lowered.startswith("could not"):
            continue
        regular = None
        match = LONG_LISTING.match(line)
        if match:
            regular = match.group("mode").startswith("-")
            columns = line.split(None, 5)
            if len(columns) < 6:
                continue
            line = columns[5]
        path = normalize_member(line)
        if not path or path in seen:
            continue
        seen.add(path)
        entries.append({"path": path, "regular": regular})
    return entries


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


def summarize_appdir(member_lines, desktop_text="", apprun_text="", truncated=False):
    """Describe an AppDir inventory without trusting or executing its payload."""
    if truncated:
        raise ValueError("AppDir file list exceeded the inspection limit")
    entries = parse_unsquashfs_listing("\n".join(member_lines))
    paths = [entry["path"] for entry in entries]
    directories = {entry["path"] for entry in entries if entry["regular"] is False}
    for path in paths:
        parts = path.split("/")
        directories.update("/".join(parts[:index]) for index in range(1, len(parts)))
    files = [path for path in paths if path not in directories]
    desktop_entry = select_desktop_entry(paths)
    apprun_path = next((path for path in paths if path.split("/")[-1] == "AppRun"), "AppRun")
    executables = sorted(
        path for path in files
        if "/" not in path and not path.startswith(".") and not Path(path).suffix
    )
    icons = sorted(path for path in files if path.startswith("usr/share/icons/") or
                   ("/" not in path and path.lower().endswith(".png")))
    libraries = sorted(path for path in files if BUNDLED_LIBRARY.search(Path(path).name))
    return {
        "member_count": len(files),
        "appdir_top": sorted({path.split("/")[0] for path in paths})[:APPDIR_TOP_CAP],
        "desktop_entry": desktop_entry,
        "desktop_fields": parse_desktop_entry(desktop_text),
        "icons": icons[:ICON_CAP],
        "apprun": {
            "path": apprun_path,
            "present": bool(paths) and apprun_path in paths,
            "script": apprun_text.lstrip().startswith("#!"),
        },
        "executables": executables[:EXECUTABLE_CAP],
        "bundled_libraries": libraries[:LIBRARY_CAP],
        "looks_like_electron": (any(path.endswith("resources/app.asar") for path in paths) or
                                any(Path(path).name == "chrome-sandbox" for path in paths)),
    }


def read_member(unsquashfs, archive, member):
    """Read one AppDir member with `unsquashfs -cat`, never extracting to disk."""
    if not member:
        return ""
    try:
        text, _ = bounded_command_output(
            [unsquashfs, "-cat", str(archive), member], MEMBER_READ_LIMIT, MEMBER_READ_TIMEOUT)
    except (OSError, subprocess.SubprocessError, TimeoutError):
        return ""
    return text


def inspect_appimage(archive_path):
    """Inspect an AppImage through unsquashfs listings; the payload is never run."""
    archive = Path(archive_path)
    if not archive.is_file():
        raise ValueError(f"AppImage path is not a regular file: {archive_path}")
    unsquashfs = shutil.which("unsquashfs")
    if not unsquashfs:
        return {"available": False, "reason": "unsquashfs is not installed; AppDir inspection skipped"}
    listing, truncated = bounded_command_output(
        [unsquashfs, "-l", str(archive)], LISTING_LIMIT, LISTING_TIMEOUT)
    if truncated:
        raise ValueError("AppDir file list exceeded the inspection limit")
    entries = parse_unsquashfs_listing(listing)
    paths = [entry["path"] for entry in entries]
    desktop_text = read_member(unsquashfs, archive, select_desktop_entry(paths))
    apprun_path = next((path for path in paths if path.split("/")[-1] == "AppRun"), "")
    apprun_text = read_member(unsquashfs, archive, apprun_path)
    summary = summarize_appdir(listing.splitlines(), desktop_text=desktop_text, apprun_text=apprun_text)
    return {"available": True, "reason": "", **summary}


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
