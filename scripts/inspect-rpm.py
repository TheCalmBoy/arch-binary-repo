"""Inspect an RPM payload through cpio listings; never installed or run.

STATUS: orphaned.  No intake, router or workflow caller exists in the
tree (only its unit test), even though .rpm is a selectable artifact
tier elsewhere -- so this evidence currently reaches neither the
deterministic gate nor the LLM.  Wiring it into package-intake evidence
is F6-owned; until then its existence is not coverage.  The summary is
partial-evidence shaped (``partial``/``*_truncated``/``unsafe_members``)
so that wiring can propagate incompleteness instead of aborting on one
hostile member or an oversized listing.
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
METADATA_LIMIT = 64 * 1024
LISTING_TIMEOUT = 60
METADATA_TIMEOUT = 30
TOP_LEVEL_CAP = 20
EXECUTABLE_CAP = 20
REQUIRE_CAP = 40
UNSAFE_SAMPLE_CAP = 10
QUERY_FORMAT = "%{NAME}\n%{VERSION}-%{RELEASE}\n%{ARCH}\n%{LICENSE}\n%{URL}\n[%{REQUIRENAME}\n]"
PACKAGE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~-]*$")
ARCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_]*$")
SONAME = re.compile(r"\.so(?:\.|$)")


def _kill_group(process):
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        if process.poll() is None:
            process.kill()


def _bounded_read(processes, stream, limit, timeout_seconds, label):
    """Read at most limit+1 bytes; exact-limit output is not truncation."""
    output = bytearray()
    deadline = time.monotonic() + timeout_seconds
    try:
        while len(output) <= limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
                raise TimeoutError(f"RPM inspection timed out: {label}")
            chunk = os.read(stream.fileno(),
                            min(4096, limit + 1 - len(output)))
            if not chunk:
                break
            output.extend(chunk)
    except BaseException:
        for process in processes:
            _kill_group(process)
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill_group(process)
        raise
    truncated = len(output) > limit
    if truncated:
        del output[limit:]
        # Drop a partial final line so it cannot pose as a whole member.
        newline = output.rfind(b"\n")
        if newline != -1:
            del output[newline + 1:]
    statuses = []
    for process in processes:
        if process.poll() is None:
            _kill_group(process)
        try:
            statuses.append(process.wait(timeout=5))
        except subprocess.TimeoutExpired:
            _kill_group(process)
            statuses.append(process.wait(timeout=5))
    return bytes(output), truncated, statuses


def _stderr_tail(process):
    try:
        data = process.stderr.read() if process.stderr else b""
    except (OSError, ValueError):
        return ""
    return data.decode("utf-8", errors="replace")[-500:].strip()


def bounded_command_output(args, limit, timeout_seconds=20):
    """Run a command; return at most `limit` bytes of stdout + truncation flag."""
    process = subprocess.Popen(args, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True)
    try:
        output, truncated, statuses = _bounded_read(
            [process], process.stdout, limit, timeout_seconds, args[0])
    finally:
        process.stdout.close()
    if statuses[0] != 0 and not truncated:
        error = subprocess.CalledProcessError(statuses[0], args)
        error.stderr_tail = _stderr_tail(process)
        raise error
    return output.decode("utf-8", errors="replace"), truncated


def bounded_pipeline_output(producer_args, consumer_args, limit, timeout_seconds=60):
    """Feed one command into another without a shell, bounded output."""
    producer = subprocess.Popen(producer_args, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    consumer = subprocess.Popen(
        consumer_args, stdin=producer.stdout, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True)
    producer.stdout.close()
    try:
        output, truncated, statuses = _bounded_read(
            [consumer, producer], consumer.stdout, limit,
            timeout_seconds, consumer_args[0])
    finally:
        consumer.stdout.close()
    if not truncated and any(status != 0 for status in statuses):
        error = subprocess.CalledProcessError(
            next(status for status in statuses if status != 0), consumer_args)
        error.stderr_tail = _stderr_tail(consumer) or _stderr_tail(producer)
        raise error
    return output.decode("utf-8", errors="replace"), truncated


def normalize_member(raw_name):
    """Map a cpio listing line to an install-root-relative payload path."""
    path = raw_name.strip()
    if path.startswith("/"):
        raise ValueError(f"unsafe RPM payload member path: {path}")
    while path.startswith("./"):
        path = path[2:]
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"unsafe RPM payload member path: {raw_name.strip()}")
    return "/".join(parts)


def parse_rpm_queryformat(text):
    """Parse the fixed-field rpm queryformat header plus one require/line.

    Header fields are untrusted: a newline inside LICENSE would shift
    every later field, so each field is shape/length validated and a
    shifted header is rejected as metadata, not relabelled as fact.
    """
    lines = text.splitlines()
    if len(lines) < 5:
        raise ValueError("rpm queryformat output was incomplete")
    metadata = {
        key: line.strip()
        for key, line in zip(("name", "version", "arch", "license", "url"), lines[:5])
    }
    if not PACKAGE_NAME.fullmatch(metadata["name"]) or len(metadata["name"]) > 128:
        raise ValueError(f"rpm header name is invalid: {metadata['name']!r}")
    if not VERSION.fullmatch(metadata["version"]) or len(metadata["version"]) > 128:
        raise ValueError(f"rpm header version is invalid: {metadata['version']!r}")
    if metadata["arch"] and (not ARCH.fullmatch(metadata["arch"])
                             or len(metadata["arch"]) > 32):
        raise ValueError(f"rpm header arch is invalid: {metadata['arch']!r}")
    if len(metadata["license"]) > 256 or any(
            ord(c) < 32 for c in metadata["license"]):
        raise ValueError("rpm header license is invalid")
    url = metadata["url"]
    if url and (len(url) > 512 or not url.startswith(("https://", "http://"))
                or any(c.isspace() for c in url)):
        raise ValueError(f"rpm header url is invalid: {url!r}")
    requires = []
    for line in lines[5:]:
        value = line.strip()
        if value and len(value) <= 256 and value not in requires:
            requires.append(value)
    metadata["requires"] = requires
    return metadata


def _split_all(entries):
    packages, non_packages = [], []
    for raw in entries:
        name = raw.strip()
        if not name:
            continue
        is_package = bool(PACKAGE_NAME.fullmatch(name)) and not SONAME.search(name)
        target = packages if is_package else non_packages
        if name not in target:
            target.append(name)
    return packages, non_packages


def split_rpm_requires(entries):
    """Separate real package names from file, soname and rpmlib capabilities."""
    packages, non_packages = _split_all(entries)
    return packages[:REQUIRE_CAP], non_packages[:REQUIRE_CAP]


def _capped(values, cap):
    values = sorted(values)
    return values[:cap], len(values), len(values) > cap


def summarize_rpm_payload(member_lines, metadata=None, truncated=False,
                          partial=False):
    """Describe an RPM payload layout without trusting its contents.

    With ``partial=True`` an oversized listing or unsafe members yield a
    partial summary with explicit flags instead of discarding all
    evidence; the default keeps the historical fail-closed raise.
    """
    if truncated and not partial:
        raise ValueError("RPM payload file list exceeded the inspection limit")
    metadata = metadata or {}
    paths, explicit_dirs, seen, unsafe = [], set(), set(), []
    for raw in member_lines:
        if not raw.strip():
            continue
        try:
            path = normalize_member(raw)
        except ValueError:
            if not partial:
                raise
            unsafe.append(raw.strip()[:200])
            continue
        if not path or path in seen:
            continue
        seen.add(path)
        paths.append(path)
        if raw.rstrip().endswith("/"):
            explicit_dirs.add(path)
    directories = set(explicit_dirs)
    for path in paths:
        parts = path.split("/")
        directories.update("/".join(parts[:index]) for index in range(1, len(parts)))
    files = [path for path in paths if path not in directories]
    all_requires, all_non_package = _split_all(metadata.get("requires") or [])
    requires, requires_count, requires_truncated = (
        all_requires[:REQUIRE_CAP], len(all_requires),
        len(all_requires) > REQUIRE_CAP)
    non_package, non_count, non_truncated = (
        all_non_package[:REQUIRE_CAP], len(all_non_package),
        len(all_non_package) > REQUIRE_CAP)
    executables = [
        path for path in files
        if (path.startswith(("usr/bin/", "usr/sbin/", "usr/libexec/"))
            and path.count("/") == 2)
        or (path.startswith("opt/") and "/bin/" in path and path.count("/") == 3)
    ]
    top_level, top_count, top_truncated = _capped(
        {path.split("/")[0] for path in files}, TOP_LEVEL_CAP)
    shown_exec, exec_count, exec_truncated = _capped(executables, EXECUTABLE_CAP)
    return {
        "name": metadata.get("name", ""),
        "version": metadata.get("version", ""),
        "arch": metadata.get("arch", ""),
        "license": metadata.get("license", ""),
        "url": metadata.get("url", ""),
        "requires": requires,
        "requires_count": requires_count,
        "requires_truncated": requires_truncated,
        "non_package_requires": non_package,
        "non_package_requires_count": non_count,
        "non_package_requires_truncated": non_truncated,
        "member_count": len(files),
        "partial": bool(truncated or unsafe),
        "listing_truncated": bool(truncated),
        "unsafe_member_count": len(unsafe),
        "unsafe_members": unsafe[:UNSAFE_SAMPLE_CAP],
        "top_level": top_level,
        "top_level_count": top_count,
        "top_level_truncated": top_truncated,
        "has_desktop_entry": any(
            path.startswith("usr/share/applications/")
            and path.endswith(".desktop") for path in files),
        "has_systemd_unit": any(
            path.startswith(("usr/lib/systemd/system/",
                             "usr/lib/systemd/user/",
                             "etc/systemd/system/"))
            and path.endswith((".service", ".timer", ".socket", ".target"))
            for path in files),
        "payload_under_opt": any(path.startswith("opt/") for path in files),
        "executables": shown_exec,
        "executables_count": exec_count,
        "executables_truncated": exec_truncated,
        # Names only: type/mode/link target are unknown, so a README in
        # usr/bin still lists as an executable candidate.
        "type_known": False,
    }


def _empty_summary():
    return summarize_rpm_payload([], metadata=None, partial=True)


def read_metadata(rpm, package):
    """Read header metadata; (metadata, error) -- failure is evidence."""
    try:
        text, truncated = bounded_command_output(
            [rpm, "-qp", "--queryformat", QUERY_FORMAT, "-p", str(package)],
            METADATA_LIMIT, METADATA_TIMEOUT)
    except (OSError, subprocess.SubprocessError, TimeoutError) as error:
        detail = getattr(error, "stderr_tail", "") or str(error)
        return None, f"rpm metadata query failed: {detail}"[:500]
    if truncated:
        return None, "rpm metadata exceeded the inspection limit"
    try:
        return parse_rpm_queryformat(text), ""
    except ValueError as error:
        return None, str(error)


def inspect_rpm(package_path):
    """Inspect an RPM through rpm2cpio and bsdtar; nothing is run.

    One unsafe member or an oversized listing returns partial evidence
    with flags; only a missing tool / unreadable payload is unavailable,
    and even then the summary shape is the same.
    """
    package = Path(package_path)
    if not package.is_file():
        raise ValueError(f"RPM path is not a regular file: {package_path}")
    rpm2cpio, bsdtar = shutil.which("rpm2cpio"), shutil.which("bsdtar")
    missing = [name for name, found in (("rpm2cpio", rpm2cpio), ("bsdtar", bsdtar)) if not found]
    if missing:
        return {"available": False, "partial": True,
                "reason": f"{' and '.join(missing)} not installed; RPM payload inspection skipped",
                "metadata_available": False, "metadata_error": "",
                **_empty_summary()}
    try:
        listing, truncated = bounded_pipeline_output(
            [rpm2cpio, str(package)], [bsdtar, "-tf", "-"],
            LISTING_LIMIT, LISTING_TIMEOUT)
    except (OSError, subprocess.SubprocessError, TimeoutError) as error:
        detail = getattr(error, "stderr_tail", "") or str(error)
        return {"available": False, "partial": True,
                "reason": f"RPM payload listing failed: {detail}"[:500],
                "metadata_available": False, "metadata_error": "",
                **_empty_summary()}
    rpm = shutil.which("rpm")
    metadata, metadata_error = read_metadata(rpm, package) if rpm else (
        None, "rpm not installed; header metadata unavailable")
    summary = summarize_rpm_payload(listing.splitlines(), metadata=metadata,
                                    truncated=truncated, partial=True)
    return {"available": True, "reason": "",
            "metadata_available": metadata is not None,
            "metadata_error": metadata_error,
            **summary,
            "partial": bool(summary["partial"] or metadata is None)}


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: inspect-rpm.py <file.rpm>")
    try:
        result = inspect_rpm(sys.argv[1])
    except (OSError, ValueError, subprocess.SubprocessError, TimeoutError) as error:
        raise SystemExit(f"could not inspect RPM: {error}") from error
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
