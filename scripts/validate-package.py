"""Validate built package metadata and reject unsafe archive member names.

Hard checks stop the build: package identity bound to the git catalog
(`packages/<pkgbase>/.SRCINFO` pkgname/version/arch and declared
provides/conflicts/replaces), archive member safety, setuid/setgid and
world-writable members, undeclared install scriptlets, symlink escapes,
ELF architecture, zstd integrity, `pacman -Qip`, and declared
dependency resolution against the configured repositories (a dependency
pacman cannot resolve makes the package uninstallable, however cleanly it
built).  Advisory checks only print `::warning::` lines: package metadata
hygiene, missing shared libraries, desktop entries, license files and
namcap findings.
"""

import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

NAME = re.compile(r"^[A-Za-z0-9@._+-]+$")
ELF_MAGIC = b"\x7fELF"
MAX_ELF_INSPECTIONS = 64
MAX_ELF_BYTES = 64 * 1024 * 1024
MAX_ELF_TOTAL_BYTES = 512 * 1024 * 1024
MAX_DESKTOP_BYTES = 1024 * 1024
MAX_ADVISORY_LINES = 20
MAX_NAMCAP_LINES = 20
ARCH_MACHINES = {"x86_64": "X86-64"}
ICON_ROOTS = ("usr/share/icons/", "usr/share/pixmaps/")
LICENSE_ROOT = "usr/share/licenses/"
APPLICATIONS_ROOT = "usr/share/applications/"
PACMAN_DATABASE_PROBE = "libc.so.6"

_warned_tools = set()


def output(*args):
    return subprocess.run(args, check=True, text=True, capture_output=True).stdout


def warn(message):
    print(f"::warning::{message}")


def warn_tool_once(tool, message):
    """Announce a missing optional tool at most once per run."""
    if tool in _warned_tools:
        return
    _warned_tools.add(tool)
    warn(message)


def has_tool(tool):
    return shutil.which(tool) is not None


def dependency_name(value):
    return re.split(r"[<>=]", value, maxsplit=1)[0].strip()


# Declared dependencies that legitimately live outside the configured
# Arch repositories (AUR or a sibling channel).  Every entry needs a
# reason; anything not listed here and not shipped by this repository
# must resolve in the configured repositories or the build fails.
# 2026-12-22: javascriptcoregtk-4.1 shipped in omniroute-rust-gui
# 1.2.3-27/-28 because this check only warned on unavailable names.
EXTERNAL_DEPENDENCIES = {
    "aria2-next-bin",  # pacz-bin; AUR package, operator installs it
    "python-playwright",  # python-playwright-captcha; AUR package
}


def own_package_names():
    """Package names this repository itself ships, from packages/*/.SRCINFO."""
    return set(own_package_versions())


def own_package_versions():
    """Map pkgname -> "pkgver-pkgrel" for packages this repository ships."""
    versions = {}
    packages_dir = Path(__file__).resolve().parent.parent / "packages"
    for srcinfo in packages_dir.glob("*/.SRCINFO"):
        pkgver = pkgrel = ""
        names = []
        for line in srcinfo.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if not sep:
                continue
            key, value = key.strip(), value.strip()
            if key == "pkgver":
                pkgver = value
            elif key == "pkgrel":
                pkgrel = value
            elif key == "pkgname" and value:
                names.append(value)
        for name in names:
            versions[name] = f"{pkgver}-{pkgrel}" if pkgrel else pkgver
    return versions


def own_dependency_satisfied(dependency, own_versions):
    """False only for an exact pin the sibling recipe does not match.

    An exact pin (omniroute-rust=$pkgver-$pkgrel) mismatching the
    sibling recipe makes the pair uninstallable however cleanly both
    build, so it must not be exempted blind. Other operators keep
    the plain own-repo exemption (None).
    """
    match = re.fullmatch(r"([A-Za-z0-9@._+-]+)=(.+)", dependency.strip())
    if not match:
        return None
    name, wanted = match.groups()
    sibling = own_versions.get(name)
    if not sibling:
        return None
    return sibling == wanted.strip()


# --- catalog allowlist ---------------------------------------------------
# This file is copied alone into the intake preflight container
# (package-intake.yml), so the .SRCINFO binding is deliberately
# self-contained here instead of importing catalog_allowlist.py, which
# holds the publish-side planner.  Tests cross-check both parsers against
# the real catalog so they cannot drift apart silently.
PKGVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~^]*$")
PKGREL = re.compile(r"^[0-9][0-9.]*$")
# makepkg auto-generates soname provides (libfoo.so=1-64); those are the
# only provides an artifact may carry beyond the .SRCINFO declaration.
SONAME_PROVIDES = re.compile(r"^[A-Za-z0-9._+-]+\.so(\.[0-9]+)*(=[^ \t]+)?$")
# .PKGINFO key -> .SRCINFO key ("conflict" is singular in .PKGINFO).
RELATIONS = {"provides": "provides", "conflict": "conflicts", "replaces": "replaces"}
# The one legitimate setuid file in the catalog: Chromium's sandbox
# helper, chmod 4755 in packages/ungoogled-chromium-bin/PKGBUILD.  Any
# other setuid/setgid regular file is rejected; adding an exception is a
# deliberate, reviewed-in-git change to this table, never an artifact's
# own claim.
SETUID_ALLOWLIST = {
    ("ungoogled-chromium-bin", "ungoogled-chromium-bin",
     "usr/lib/chromium/chrome-sandbox"),
}
ROOT_MEMBERS = {".PKGINFO", ".MTREE", ".BUILDINFO"}


def parse_srcinfo(text, source=".SRCINFO"):
    """Parse .SRCINFO into global attributes plus per-pkgname sections."""
    parsed = {"pkgbase": None, "global": {}, "packages": {}}
    section = parsed["global"]
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not key or not value:
            raise ValueError(f"{source}:{lineno}: malformed .SRCINFO line {line!r}")
        if key == "pkgbase":
            if parsed["pkgbase"] is not None or section is not parsed["global"]:
                raise ValueError(f"{source}:{lineno}: duplicate or misplaced pkgbase")
            parsed["pkgbase"] = value
            continue
        if key == "pkgname":
            if not NAME.fullmatch(value) or value in parsed["packages"]:
                raise ValueError(f"{source}:{lineno}: invalid or duplicate pkgname {value!r}")
            section = parsed["packages"][value] = {}
            continue
        section.setdefault(key, []).append(value)
    if not parsed["pkgbase"] or not NAME.fullmatch(parsed["pkgbase"]):
        raise ValueError(f"{source}: missing or invalid pkgbase")
    if not parsed["packages"]:
        raise ValueError(f"{source}: declares no pkgname")
    return parsed


def _srcinfo_scalar(parsed, pkgname, key):
    values = parsed["packages"].get(pkgname, {}).get(key) \
        or parsed["global"].get(key) or []
    return values[0] if values else None


def _srcinfo_values(parsed, pkgname, key, arch=None):
    keys = [key] + ([f"{key}_{arch}"] if arch else
                    [name for name in list(parsed["global"])
                     + list(parsed["packages"].get(pkgname, {}))
                     if name.startswith(key + "_")])
    result = []
    for name in keys:
        for scope in (parsed["global"], parsed["packages"].get(pkgname, {})):
            for value in scope.get(name, []):
                if value not in result:
                    result.append(value)
    return result


def srcinfo_spec(parsed, pkgname, arch=None):
    """The exact identity one catalog pkgname is allowed to be signed as."""
    if pkgname not in parsed["packages"]:
        raise ValueError(f"{parsed['pkgbase']}: {pkgname!r} is not in .SRCINFO")
    epoch = _srcinfo_scalar(parsed, pkgname, "epoch")
    pkgver = _srcinfo_scalar(parsed, pkgname, "pkgver")
    pkgrel = _srcinfo_scalar(parsed, pkgname, "pkgrel")
    arches = _srcinfo_values(parsed, pkgname, "arch")
    if epoch is not None and not epoch.isdigit():
        raise ValueError(f"{pkgname}: invalid epoch {epoch!r}")
    if not pkgver or not PKGVER.fullmatch(pkgver):
        raise ValueError(f"{pkgname}: missing or invalid pkgver {pkgver!r}")
    if not pkgrel or not PKGREL.fullmatch(pkgrel):
        raise ValueError(f"{pkgname}: missing or invalid pkgrel {pkgrel!r}")
    if not arches:
        raise ValueError(f"{pkgname}: .SRCINFO declares no arch")
    version = f"{pkgver}-{pkgrel}"
    return {
        "pkgbase": parsed["pkgbase"], "pkgname": pkgname, "epoch": epoch,
        "pkgver": pkgver, "pkgrel": pkgrel,
        "version": f"{epoch}:{version}" if epoch else version,
        "arch": arches,
        "relations": {srcinfo_key: _srcinfo_values(parsed, pkgname, srcinfo_key, arch)
                      for srcinfo_key in RELATIONS.values()},
        "install": _srcinfo_scalar(parsed, pkgname, "install"),
        "changelog": _srcinfo_scalar(parsed, pkgname, "changelog"),
    }


def catalog_srcinfo(expected_pkgbase):
    """Load packages/<pkgbase>/.SRCINFO relative to this script.

    Works in the full checkout and in the intake preflight, which copies
    this script plus the single candidate package directory.
    """
    path = Path(__file__).resolve().parent.parent / "packages" \
        / expected_pkgbase / ".SRCINFO"
    if not path.is_file():
        raise ValueError(
            f"no catalog .SRCINFO for {expected_pkgbase!r} at {path}; "
            "an artifact with no git catalog entry is never validated "
            "against itself")
    parsed = parse_srcinfo(path.read_text(encoding="utf-8"), source=str(path))
    if parsed["pkgbase"] != expected_pkgbase:
        raise ValueError(
            f".SRCINFO pkgbase {parsed['pkgbase']!r} != expected {expected_pkgbase!r}")
    return parsed


def check_artifact_against_spec(metadata, spec, filename):
    """Deterministic identity/relation errors for one artifact (pure)."""
    errors = []

    def single(key):
        values = metadata.get(key, [])
        return values[0] if len(values) == 1 else None

    for key, wanted in (("pkgbase", spec["pkgbase"]), ("pkgname", spec["pkgname"]),
                        ("pkgver", spec["version"])):
        actual = single(key)
        if actual != wanted:
            errors.append(f".PKGINFO {key} {actual!r} != .SRCINFO {wanted!r}")
    arch = single("arch")
    if arch not in spec["arch"] or arch not in {"x86_64", "any"}:
        errors.append(f".PKGINFO arch {arch!r} is not in .SRCINFO arch "
                      f"{spec['arch']} for this repository")
    wanted_name = (f"{spec['pkgname']}-{spec['pkgver']}-{spec['pkgrel']}"
                   f"-{arch}.pkg.tar.zst")
    if filename != wanted_name:
        errors.append(f"artifact filename {filename!r} != expected {wanted_name!r}")
    for pkginfo_key, srcinfo_key in RELATIONS.items():
        allowed = set(spec["relations"].get(srcinfo_key, []))
        for value in metadata.get(pkginfo_key, []):
            if value in allowed:
                continue
            if pkginfo_key == "provides" and SONAME_PROVIDES.fullmatch(value):
                continue  # makepkg-generated soname provides
            errors.append(
                f"undeclared {srcinfo_key} {value!r}: not in "
                f"packages/{spec['pkgbase']}/.SRCINFO "
                f"(declared: {sorted(allowed)}); artifact-only relations "
                "are never signed")
    return errors


def check_root_members(members, spec):
    """Only declared scriptlets/changelogs may ride at the archive root."""
    errors = []
    roots = {path.removeprefix("./").rstrip("/") for path in members
             if "/" not in path.removeprefix("./").rstrip("/")}
    allowed = set(ROOT_MEMBERS)
    if spec["install"]:
        allowed.add(".INSTALL")
    if spec["changelog"]:
        allowed.add(".CHANGELOG")
    for member in sorted(roots):
        if member.startswith(".") and member not in allowed:
            errors.append(
                f"undeclared root member {member!r} in artifact "
                f"(allowed: {sorted(allowed)}); an .INSTALL scriptlet "
                "must be declared with install= in the recipe/.SRCINFO")
    if spec["install"] and ".INSTALL" not in roots:
        errors.append(f".SRCINFO declares install={spec['install']} but the "
                      "artifact has no .INSTALL member")
    if ".PKGINFO" not in roots:
        errors.append("artifact has no .PKGINFO member")
    return errors


def unsafe_mode_entries(payload, pkgbase, pkgname):
    """Setuid/setgid files and world-writable members (pure).

    World-writable sticky directories (1777, the /tmp pattern) are the
    one legitimate exception; setgid directories are left alone, setuid
    or setgid regular files are not, apart from SETUID_ALLOWLIST.
    """
    errors = []
    for name, mode, kind in (payload or {}).get("modes", []):
        if kind == "file" and mode & 0o6000:
            if (pkgbase, pkgname, name) in SETUID_ALLOWLIST and mode & 0o4000 \
                    and not mode & 0o2000:
                continue
            errors.append(f"setuid/setgid file {name} (mode {mode:04o}) is "
                          "not in the catalog setuid allowlist")
        if mode & 0o002 and not (kind == "dir" and mode & 0o1000):
            errors.append(f"world-writable {kind} {name} (mode {mode:04o})")
    for name in (payload or {}).get("special", []):
        errors.append(f"special file member {name} (device/fifo) must not "
                      "ship in a package")
    return errors


def fail_with_evidence(message, evidence):
    """Reject with a complete evidence bundle for LLM-fallback diagnosis."""
    bundle = {"schema": "arch-binary/validate-evidence/v1",
              "decision": "reject", "error": message, **evidence}
    print("EVIDENCE_BUNDLE_BEGIN", file=sys.stderr)
    print(json.dumps(bundle, indent=2, sort_keys=True, default=str),
          file=sys.stderr)
    print("EVIDENCE_BUNDLE_END", file=sys.stderr)
    raise SystemExit(message)


def pacman_resolves(dependency):
    """True when pacman can resolve the dependency (name, provides, version)."""
    result = subprocess.run(
        ["pacman", "-S", "--print", "--noconfirm", dependency],
        text=True, capture_output=True)
    return result.returncode == 0


def verify_dependencies(dependencies, own_packages=None, own_versions=None):
    """Hard gate: every declared dependency must resolve or be a named exception.

    Runs in the clean build container against current Arch repositories,
    so this is the clean-install resolution check: a package whose
    depends pacman cannot resolve never reaches publish.
    """
    result = subprocess.run(["pacman", "-T", *dependencies], text=True, capture_output=True)
    if result.returncode == 0:
        return
    unsatisfied = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not unsatisfied:
        raise SystemExit(f"could not evaluate declared dependencies: {result.stderr.strip()[:300]}")
    if own_versions is None and own_packages is None:
        own_versions = own_package_versions()
    if own_packages is None:
        own_packages = set(own_versions or ())
    unavailable = []
    missing = []
    for dependency in unsatisfied:
        name = dependency_name(dependency)
        if name in own_packages and own_versions is not None:
            if own_dependency_satisfied(dependency, own_versions) is False:
                unavailable.append(
                    f"{dependency} (sibling recipe ships {own_versions[name]})")
                continue
        if name in own_packages or name in EXTERNAL_DEPENDENCIES:
            print(f"::warning::declared dependency is provided outside the configured repositories: {dependency}")
        elif pacman_resolves(dependency):
            missing.append(dependency)
        else:
            unavailable.append(dependency)
    if unavailable:
        raise SystemExit(
            "declared dependencies cannot be resolved in the configured "
            "repositories (package would be uninstallable): " + ", ".join(unavailable))
    if missing:
        raise SystemExit("declared dependencies are available but were not installed: " + ", ".join(missing))


def is_entry_point_member(name):
    """Entry points run on the package architecture; bundled prebuilds may target others."""
    return any(part in {"bin", "sbin"} for part in name.split("/")[:-1])


def is_elf(head):
    """True when the first bytes of a member are the ELF magic number."""
    return bytes(head[: len(ELF_MAGIC)]) == ELF_MAGIC


def parse_readelf_machine(text):
    """Extract the `Machine:` value from `readelf -h` output."""
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip() == "Machine":
            return value.strip()
    return ""


def elf_matches_arch(machine, arch):
    """True when an ELF machine matches the package architecture.

    Only x86_64 is constrained; `any` packages carry no machine expectation.
    """
    expected = ARCH_MACHINES.get(arch)
    if not expected:
        return True
    return bool(machine) and expected in machine


def linker_names(text):
    """Extract unique DT_NEEDED sonames from `readelf -d` output."""
    names = []
    for line in text.splitlines():
        if "(NEEDED)" not in line:
            continue
        match = re.search(r"\[([^\]]+)\]", line)
        if not match:
            continue
        name = match.group(1).strip()
        if name and name not in names:
            names.append(name)
    return names


def parse_desktop_entry(text):
    """Parse a desktop entry into its first value per key."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key or key in values:
            continue
        values[key] = value.strip()
    return values


def desktop_icons(text):
    """Return the Icon= values of a desktop entry, one per group entry."""
    icons = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator and key.strip() == "Icon":
            value = value.strip()
            if value and value not in icons:
                icons.append(value)
    return icons


def icon_names(files):
    """Basenames (with and without suffix) of icon files shipped by the payload."""
    names = set()
    for path in files:
        if not path.startswith(ICON_ROOTS):
            continue
        base = posixpath.basename(path)
        if not base:
            continue
        names.add(base)
        names.add(posixpath.splitext(base)[0])
    return names


def icon_reference_matches(icon, files, names=None):
    """True when an Icon= value resolves to an icon shipped by the payload."""
    if not icon:
        return True
    if icon.startswith("/"):
        return icon.lstrip("/") in files
    names = icon_names(files) if names is None else names
    candidate = posixpath.basename(icon)
    return candidate in names or posixpath.splitext(candidate)[0] in names


def has_license_file(files):
    """True when the payload installs a file under usr/share/licenses/."""
    return any(
        path.startswith(LICENSE_ROOT) and posixpath.basename(path) for path in files
    )


def license_needs_warning(files, licenses):
    """True when no license file is shipped and the PKGINFO license is not 'custom'."""
    if any(value.strip().lower().split(":")[0] == "custom" for value in licenses):
        return False
    return not has_license_file(files)


def provided_libraries(files):
    """Sonames the package itself ships, taken from payload basenames."""
    return {posixpath.basename(path) for path in files if path}


def missing_libraries(needed, provided, resolve):
    """Sonames neither packaged nor resolvable; a failing resolver never fails the build."""
    missing = []
    for soname in needed:
        if soname in provided or soname in missing:
            continue
        try:
            resolved = bool(resolve(soname))
        except Exception:
            resolved = True
        if not resolved:
            missing.append(soname)
    return missing


def pacman_file_provider(soname):
    """True when the configured repositories own a file with this soname."""
    result = subprocess.run(["pacman", "-Fq", soname], text=True, capture_output=True)
    return result.returncode == 0 and bool(result.stdout.strip())


def scan_stream(stream):
    """Stream an uncompressed package tar once and keep what the advisory checks need.

    Streaming keeps memory bounded: only the first bytes of every regular member,
    the bounded ELF members and the bounded desktop entries are retained.
    """
    payload = {
        "files": [],
        "dirs": [],
        "links": [],
        "elves": [],
        "elf_bytes": 0,
        "elf_skipped": 0,
        "desktop": [],
        "modes": [],
        "special": [],
    }
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            name = member.name.removeprefix("./").rstrip("/")
            if member.isdir():
                payload["dirs"].append(name)
                payload["modes"].append((name, member.mode, "dir"))
                continue
            if member.issym() or member.islnk():
                payload["links"].append(name)
                continue
            if not member.isreg():
                payload["special"].append(name)
                continue
            payload["modes"].append((name, member.mode, "file"))
            payload["files"].append(name)
            handle = archive.extractfile(member)
            if handle is None:
                continue
            head = handle.read(len(ELF_MAGIC))
            if is_elf(head):
                entry_point = is_entry_point_member(name)
                retained = sum(1 for item in payload["elves"] if item[2] == entry_point)
                if retained >= MAX_ELF_INSPECTIONS or payload["elf_bytes"] >= MAX_ELF_TOTAL_BYTES:
                    payload["elf_skipped"] += 1
                    continue
                data = head + handle.read(MAX_ELF_BYTES)
                if handle.read(1):
                    payload["elf_skipped"] += 1
                    continue
                payload["elf_bytes"] += len(data)
                payload["elves"].append((name, data, entry_point))
            elif name.startswith(APPLICATIONS_ROOT) and name.endswith(".desktop"):
                text = head + handle.read(MAX_DESKTOP_BYTES)
                payload["desktop"].append((name, text.decode("utf-8", "replace")))
    return payload


def scan_payload(package):
    """Decompress and stream the package; return None when the payload cannot be read."""
    process = subprocess.Popen(
        ["zstd", "-dc", str(package)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    try:
        return scan_stream(process.stdout)
    except (tarfile.TarError, OSError, EOFError) as error:
        warn(f"could not inspect the payload of {package.name}: {error}")
        return None
    finally:
        if process.stdout is not None:
            process.stdout.close()
        process.wait()


def readelf_machine(path):
    result = subprocess.run(["readelf", "-h", str(path)], text=True, capture_output=True)
    return parse_readelf_machine(result.stdout) if result.returncode == 0 else ""


def readelf_needed(path):
    result = subprocess.run(["readelf", "-d", str(path)], text=True, capture_output=True)
    if result.returncode != 0:
        return []
    return linker_names(result.stdout)


def inspect_elfs(payload):
    """Extract inspected ELF members to a temp dir and read their header facts."""
    if not payload or not payload["elves"]:
        return []
    if not has_tool("readelf"):
        warn_tool_once("readelf", "readelf is not installed; skipping ELF inspection")
        return []
    facts = []
    with tempfile.TemporaryDirectory() as workdir:
        for index, (name, data, entry_point) in enumerate(payload["elves"]):
            member = Path(workdir) / f"member-{index}.elf"
            member.write_bytes(data)
            facts.append(
                {
                    "member": name,
                    "entry_point": entry_point,
                    "machine": readelf_machine(member),
                    "needed": readelf_needed(member),
                }
            )
    return facts


def enforce_elf_architecture(package, payload, facts, arch):
    """HARD: every inspected ELF must match the package architecture."""
    if payload is not None and payload["elf_skipped"]:
        warn(
            f"{package.name}: inspected {len(facts)} ELF member(s) and skipped "
            f"{payload['elf_skipped']} more"
        )
    if arch not in ARCH_MACHINES:
        return
    failing, bundled = [], []
    for fact in facts:
        if not fact["machine"]:
            warn(f"{package.name}: could not read the ELF header of {fact['member']}")
            continue
        if elf_matches_arch(fact["machine"], arch):
            continue
        target = failing if fact["entry_point"] else bundled
        target.append(f"{fact['member']} ({fact['machine']})")
    if bundled:
        warn(
            f"{package.name}: {len(bundled)} bundled non-{arch} ELF file(s) shipped for other platforms: "
            + ", ".join(bundled[:3])
        )
    if failing:
        raise SystemExit(
            f"entry point architecture does not match {arch} in {package.name}: "
            + ", ".join(failing[:5])
        )


def report_missing_libraries(package, payload, facts):
    """ADVISORY: DT_NEEDED sonames neither packaged nor owned by a repository."""
    if payload is None or not facts:
        return
    needed = []
    for fact in facts:
        for soname in fact["needed"]:
            if soname not in needed:
                needed.append(soname)
    if not needed:
        return
    if not has_tool("readelf"):
        return
    if not has_tool("pacman"):
        warn_tool_once("pacman", "pacman is not installed; skipping shared library resolution")
        return
    if not pacman_file_provider(PACMAN_DATABASE_PROBE):
        warn_tool_once(
            "pacman-files",
            "pacman files database is unavailable; skipping shared library resolution",
        )
        return
    missing = missing_libraries(needed, provided_libraries(payload["files"]), pacman_file_provider)
    for soname in missing[:MAX_ADVISORY_LINES]:
        warn(f"{package.name}: shared library is neither packaged nor available from a repository: {soname}")
    if len(missing) > MAX_ADVISORY_LINES:
        warn(f"{package.name}: {len(missing) - MAX_ADVISORY_LINES} further unresolved shared library entry(ies) omitted")


def report_desktop_entries(package, payload):
    """ADVISORY: desktop entries need icons that the package actually ships."""
    if payload is None or not payload["desktop"]:
        return
    files = payload["files"]
    if not any(path.startswith("usr/share/icons/") for path in files):
        warn(f"{package.name}: desktop entries are installed but the package ships no usr/share/icons/ entry")
        return
    names = icon_names(files)
    for name, text in payload["desktop"]:
        icons = desktop_icons(text)
        if not icons:
            warn(f"{package.name}: desktop entry declares no Icon= value: {name}")
        for icon in icons:
            if not icon_reference_matches(icon, files, names):
                warn(f"{package.name}: desktop entry icon is not shipped by the package: {name} Icon={icon}")


def report_license(package, payload, metadata):
    """ADVISORY: a non-custom license should ship its text under usr/share/licenses/."""
    if payload is None:
        return
    licenses = metadata.get("license", [])
    if not license_needs_warning(payload["files"], licenses):
        return
    declared = ", ".join(value for value in licenses if value) or "none"
    warn(
        f"{package.name}: no license file under usr/share/licenses/ and license is not 'custom' "
        f"({declared})"
    )


def report_namcap(package):
    """ADVISORY: surface namcap findings as warnings, capped and never failing."""
    if not has_tool("namcap"):
        warn_tool_once("namcap", "namcap is not installed; skipping namcap findings")
        return
    result = subprocess.run(["namcap", str(package)], text=True, capture_output=True)
    lines = [
        line.strip()
        for line in (result.stdout + result.stderr).splitlines()
        if line.strip()
    ]
    for line in lines[:MAX_NAMCAP_LINES]:
        warn(f"namcap: {line}")
    if len(lines) > MAX_NAMCAP_LINES:
        warn(f"namcap: {len(lines) - MAX_NAMCAP_LINES} further line(s) omitted")



def main():
    args = sys.argv[2:]
    check_dependencies = bool(args and args[0] == "--check-dependencies")
    if check_dependencies:
        args = args[1:]
    if len(sys.argv) < 3 or not args:
        raise SystemExit("usage: validate-package.py EXPECTED-PKGBASE [--check-dependencies] PACKAGE...")
    expected = sys.argv[1]
    if not NAME.fullmatch(expected):
        raise SystemExit(f"invalid expected pkgbase: {expected!r}")
    try:
        parsed = catalog_srcinfo(expected)
        catalog_specs = {pkgname: srcinfo_spec(parsed, pkgname)
                         for pkgname in parsed["packages"]}
    except (OSError, ValueError) as error:
        fail_with_evidence(str(error), {"expected_pkgbase": expected})
    seen = set()
    seen_files = set()
    for package in map(Path, args):
        try:
            info = output("bsdtar", "-xOf", str(package), ".PKGINFO")
        except Exception as error:
            fail_with_evidence(
                f"could not read .PKGINFO from {package.name}: {error}",
                {"expected_pkgbase": expected, "artifact": package.name,
                 "catalog": catalog_specs})
        metadata = {}
        for line in info.splitlines():
            key, sep, value = line.partition(" = ")
            if sep:
                metadata.setdefault(key, []).append(value.strip())
        name = metadata.get("pkgname", [""])[0]
        arch = metadata.get("arch", [""])[0]
        evidence = {"expected_pkgbase": expected, "artifact": package.name,
                    "artifact_metadata": metadata, "catalog": catalog_specs}
        if name not in catalog_specs:
            fail_with_evidence(
                f"invalid metadata in {package.name}: pkgname={name!r} is not "
                f"declared in packages/{expected}/.SRCINFO "
                f"(declared: {sorted(catalog_specs)}); extras are never signed",
                evidence)
        if name in seen:
            fail_with_evidence(f"duplicate package name: {name}", evidence)
        if package.name in seen_files:
            fail_with_evidence(f"duplicate artifact filename: {package.name}",
                               evidence)
        seen.add(name)
        seen_files.add(package.name)
        spec = srcinfo_spec(parsed, name, arch=arch)
        evidence["spec"] = spec
        errors = check_artifact_against_spec(metadata, spec, package.name)
        if errors:
            fail_with_evidence(
                f"artifact does not match the git catalog allowlist: "
                + "; ".join(errors), evidence)
        members = output("bsdtar", "-tf", str(package)).splitlines()
        if not members or any(
            path.startswith("/") or ".." in Path(path.removeprefix("./")).parts for path in members
        ):
            fail_with_evidence(f"unsafe archive member path in {package.name}",
                               {**evidence, "members": members})
        errors = check_root_members(members, spec)
        if errors:
            fail_with_evidence("; ".join(errors),
                               {**evidence, "members": members})
        installed = {path.removeprefix("./").rstrip("/") for path in members}
        listing = output("bsdtar", "-tvf", str(package)).splitlines()
        for line in listing:
            if " -> " in line:
                member, target = line.rsplit(" -> ", 1)
            elif " link to " in line:
                member, target = line.rsplit(" link to ", 1)
            else:
                continue
            member_path = member.split()[-1].removeprefix("./")
            if target.startswith("/"):
                if posixpath.normpath(target).lstrip("/") not in installed:
                    fail_with_evidence(
                        f"link target leaves the package contents in "
                        f"{package.name}: {member_path} -> {target}", evidence)
                print(f"::warning::absolute symlink inside the package: {member_path} -> {target}")
                continue
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(member_path), target))
            if resolved == ".." or resolved.startswith("../"):
                fail_with_evidence(
                    f"unsafe link target in {package.name}: {target}", evidence)
        payload = scan_payload(package)
        if payload is None:
            fail_with_evidence(
                f"could not inspect the payload of {package.name}; refusing "
                "to validate modes/ELF architecture blind", evidence)
        errors = unsafe_mode_entries(payload, expected, name)
        if errors:
            fail_with_evidence(
                f"unsafe member modes in {package.name}: " + "; ".join(errors),
                {**evidence, "modes": payload.get("modes", []),
                 "special": payload.get("special", [])})
        facts = inspect_elfs(payload)
        enforce_elf_architecture(package, payload, facts, arch)
        report_missing_libraries(package, payload, facts)
        report_desktop_entries(package, payload)
        report_license(package, payload, metadata)
        report_namcap(package)
        dependencies = [line.partition(" = ")[2] for line in info.splitlines() if line.startswith("depend = ")]
        if check_dependencies and dependencies:
            verify_dependencies(dependencies)
        subprocess.run(["zstd", "-t", str(package)], check=True, capture_output=True)
        if not has_tool("pacman"):
            raise SystemExit(f"pacman is not installed; cannot inspect metadata of {package.name}")
        output("pacman", "-Qip", str(package))
    if not seen:
        raise SystemExit("no package artifacts were validated")
    missing = sorted(set(catalog_specs) - seen)
    if missing:
        # A partial split build must not silently drop members at publish;
        # removing a member means removing it from .SRCINFO, after which
        # deletion propagation removes it from the repository.
        fail_with_evidence(
            f"pkgbase {expected} validated only {sorted(seen)}; split "
            f"member(s) {missing} declared in .SRCINFO are missing",
            {"expected_pkgbase": expected, "catalog": catalog_specs,
             "validated": sorted(seen), "missing": missing})


if __name__ == "__main__":
    main()
