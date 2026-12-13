#!/usr/bin/env python3
"""Inspect an RPM payload through cpio listings; the package is never installed or run."""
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
METADATA_LIMIT = 64 * 1024
LISTING_TIMEOUT = 60
METADATA_TIMEOUT = 30
TOP_LEVEL_CAP = 20
EXECUTABLE_CAP = 20
REQUIRE_CAP = 40
QUERY_FORMAT = "%{NAME}\n%{VERSION}-%{RELEASE}\n%{ARCH}\n%{LICENSE}\n%{URL}\n[%{REQUIRENAME}\n]"
PACKAGE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
SONAME = re.compile(r"\.so(?:\.|$)")


def bounded_command_output(args, limit, timeout_seconds=20):
    """Run a command and return at most `limit` bytes of stdout plus a truncation flag."""
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    output = bytearray()
    deadline = time.monotonic() + timeout_seconds
    try:
        while len(output) < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                raise TimeoutError(f"RPM inspection timed out: {args[0]}")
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
    if status != 0 and not truncated:
        raise subprocess.CalledProcessError(status, args)
    return output.decode("utf-8", errors="replace"), truncated


def bounded_pipeline_output(producer_args, consumer_args, limit, timeout_seconds=60):
    """Feed one command into another without a shell, bounded by `limit` bytes of output."""
    producer = subprocess.Popen(producer_args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    consumer = subprocess.Popen(
        consumer_args, stdin=producer.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    producer.stdout.close()
    output = bytearray()
    deadline = time.monotonic() + timeout_seconds
    try:
        while len(output) < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([consumer.stdout], [], [], remaining)[0]:
                raise TimeoutError(f"RPM payload inspection timed out: {consumer_args[0]}")
            chunk = os.read(consumer.stdout.fileno(), min(4096, limit - len(output)))
            if not chunk:
                break
            output.extend(chunk)
        truncated = len(output) == limit
        if consumer.poll() is None:
            consumer.kill()
        if producer.poll() is None:
            producer.kill()
        status = consumer.wait(timeout=5)
        producer_status = producer.wait(timeout=5)
    except BaseException:
        for process in (consumer, producer):
            if process.poll() is None:
                process.kill()
            process.wait()
        raise
    finally:
        consumer.stdout.close()
    if not truncated and (status != 0 or producer_status != 0):
        raise subprocess.CalledProcessError(status or producer_status, consumer_args)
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
    """Parse the fixed-field rpm queryformat header followed by one require per line."""
    lines = text.splitlines()
    if len(lines) < 5:
        raise ValueError("rpm queryformat output was incomplete")
    metadata = {
        key: line.strip()
        for key, line in zip(("name", "version", "arch", "license", "url"), lines[:5])
    }
    if not metadata["name"] or not metadata["version"]:
        raise ValueError("rpm header metadata lacks Name or Version")
    requires = []
    for line in lines[5:]:
        value = line.strip()
        if value and value not in requires:
            requires.append(value)
    metadata["requires"] = requires
    return metadata


def split_rpm_requires(entries):
    """Separate real package names from file, soname and rpmlib capabilities."""
    packages, non_packages = [], []
    for raw in entries:
        name = raw.strip()
        if not name:
            continue
        is_package = bool(PACKAGE_NAME.fullmatch(name)) and not SONAME.search(name)
        target = packages if is_package else non_packages
        if name not in target:
            target.append(name)
    return packages[:REQUIRE_CAP], non_packages[:REQUIRE_CAP]


def summarize_rpm_payload(member_lines, metadata=None, truncated=False):
    """Describe an RPM payload layout without trusting or executing its contents."""
    if truncated:
        raise ValueError("RPM payload file list exceeded the inspection limit")
    metadata = metadata or {}
    paths, explicit_dirs, seen = [], set(), set()
    for raw in member_lines:
        if not raw.strip():
            continue
        path = normalize_member(raw)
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
    requires, non_package_requires = split_rpm_requires(metadata.get("requires") or [])
    executables = [
        path for path in files
        if (path.startswith("usr/bin/") and path.count("/") == 2)
        or (path.startswith("opt/") and "/bin/" in path and path.count("/") == 3)
    ]
    return {
        "name": metadata.get("name", ""),
        "version": metadata.get("version", ""),
        "arch": metadata.get("arch", ""),
        "license": metadata.get("license", ""),
        "url": metadata.get("url", ""),
        "requires": requires,
        "non_package_requires": non_package_requires,
        "member_count": len(files),
        "top_level": sorted({path.split("/")[0] for path in files})[:TOP_LEVEL_CAP],
        "has_desktop_entry": any(path.endswith(".desktop") for path in files),
        "has_systemd_unit": any(path.startswith("usr/lib/systemd/") or path.endswith(".service")
                                for path in files),
        "payload_under_opt": any(path.startswith("opt/") for path in files),
        "executables": sorted(executables)[:EXECUTABLE_CAP],
    }


def read_metadata(rpm, package):
    """Read header metadata with `rpm -qp`, returning None when the query fails."""
    try:
        text, truncated = bounded_command_output(
            [rpm, "-qp", "--queryformat", QUERY_FORMAT, "-p", str(package)],
            METADATA_LIMIT, METADATA_TIMEOUT)
    except (OSError, subprocess.SubprocessError, TimeoutError):
        return None
    if truncated:
        return None
    try:
        return parse_rpm_queryformat(text)
    except ValueError:
        return None


def inspect_rpm(package_path):
    """Inspect an RPM through rpm2cpio and bsdtar; nothing is installed or executed."""
    package = Path(package_path)
    if not package.is_file():
        raise ValueError(f"RPM path is not a regular file: {package_path}")
    rpm2cpio, bsdtar = shutil.which("rpm2cpio"), shutil.which("bsdtar")
    missing = [name for name, found in (("rpm2cpio", rpm2cpio), ("bsdtar", bsdtar)) if not found]
    if missing:
        return {"available": False, "reason": f"{' and '.join(missing)} not installed; RPM payload inspection skipped"}
    listing, truncated = bounded_pipeline_output(
        [rpm2cpio, str(package)], [bsdtar, "-tf", "-"], LISTING_LIMIT, LISTING_TIMEOUT)
    if truncated:
        raise ValueError("RPM payload file list exceeded the inspection limit")
    rpm = shutil.which("rpm")
    metadata = read_metadata(rpm, package) if rpm else None
    summary = summarize_rpm_payload(listing.splitlines(), metadata=metadata)
    return {"available": True, "reason": "", "metadata_available": metadata is not None, **summary}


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
