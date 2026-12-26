"""Collect verifiable package intake evidence without executing upstream code.

Deterministic first, LLM fallback only: the recipe and evidence here are
generated and verified deterministically; the AI router is invoked only
when llm_fallback_reasons() finds genuine ambiguity, and then it receives
the full evidence bundle (diff, build logs, validation output,
catalog/.SRCINFO state, naming rule) with upstream/issue text isolated as
untrusted data. No human review ever: deterministic gates decide.
Naming rule: the -bin suffix is only for upstream-binary repacks; source builds use the plain name without -bin.
"""
import hashlib
import importlib.util
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._+-]{0,63}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# Bare release-asset filename. Debian-style ~ (foo_1.0~rc1_amd64.deb) and
# @ (foo@1.0-linux.tar.gz) are legit GitHub asset names; both are safe in
# the quoted renderer positions. Leading char stays alphanumeric so a
# name can never read as a ~home expansion or an option.
ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._+~-]{0,199}$")
MAX_ASSET_BYTES = 512 * 1024 * 1024
CHECKSUM_MANIFESTS = ("SHA256SUMS", "SHA256SUMS.txt", "sha256sums.txt",
                      "checksums.txt", "checksums.sha256")


NAMING_RULE = ("Naming rule: the -bin suffix is only for upstream-binary repacks; "
               "source builds use the plain name without -bin.")
UNTRUSTED_OPEN = "<<<UNTRUSTED_DATA"
UNTRUSTED_CLOSE = "<<<END_UNTRUSTED_DATA>>>"


def sanitize_untrusted(value, limit=6000):
    """Neutralise upstream/issue text: strip controls, delimiter forgeries,
    and fake authority headers; truncate. It stays data, never instructions."""
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(value or ""))
    text = text.replace(UNTRUSTED_OPEN, "<<<UNTRUSTED-DATA").replace(
        UNTRUSTED_CLOSE, "<<<END-UNTRUSTED-DATA>>>")
    text = re.sub(r"(?im)^\s*(system|developer|trusted_evidence|deterministic_gate)\s*:",
                  r"\1 (quoted):", text)
    return text[:limit] + ("\n[truncated]" if len(text) > limit else "")


def sanitize_for_github(value, limit=6000):
    """Make untrusted text safe to embed in a PR body or issue comment.

    AI reports, upstream notes and resolver errors are data, not GitHub
    commands: closing keywords must not close arbitrary issues on merge,
    @mentions must not ping people, and code fences must not break out.
    """
    text = sanitize_untrusted(value, limit)
    zwsp = chr(0x200b)
    text = re.sub(r"(?i)\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s+(#[0-9]+)",
                  lambda m: f"{m.group(1)} {zwsp}{m.group(3)}", text)
    text = text.replace("@", "@" + zwsp).replace("```", "`" + zwsp + "``")
    return text


def wrap_untrusted(label, value, limit=6000):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(label))[:64]
    return f"{UNTRUSTED_OPEN} label={safe}>>>\n{sanitize_untrusted(value, limit)}\n{UNTRUSTED_CLOSE}"


def llm_fallback_reasons(evidence):
    """Deterministic ambiguity check: [] means the deterministic recipe is
    accepted as-is and the LLM is not invoked at all."""
    reasons = []
    deb = evidence.get("deb_package_evidence") or {}
    if deb.get("unmapped_debian_dependencies"):
        reasons.append("unmapped Debian dependencies: "
                       + ", ".join(deb["unmapped_debian_dependencies"][:10]))
    ranking = evidence.get("artifact_ranking") or {}
    if ranking.get("note"):
        reasons.append(ranking["note"])
    arch = evidence.get("arch_package_evidence") or {}
    if arch.get("relation_issues"):
        reasons.append("upstream .PKGINFO relations were dropped or rejected: "
                       + "; ".join(str(item) for item in arch["relation_issues"][:10]))
    elf = evidence.get("elf_evidence") or {}
    if elf.get("unresolved"):
        reasons.append("unresolved ELF sonames: " + ", ".join(
            str(item) for item in elf["unresolved"][:10]))
    if elf.get("foreign_count"):
        reasons.append(f"{elf['foreign_count']} foreign-arch ELF payloads")
    if not any(evidence.get(key) for key in
               ("arch_package_evidence", "deb_package_evidence", "tar_package_evidence")):
        reasons.append("generic archive recipe: payload layout was not classified deterministically")
    if (deb.get("electron_bundle") or (evidence.get("arch_package_evidence") or {}).get("electron_bundle")) \
            and not evidence.get("launcher"):
        reasons.append("electron bundle without a deterministic /usr/bin launcher")
    return reasons


def build_router_payload(pkgbase, issue, run_id, attempt, evidence, files,
                         catalog_state, diff="", build_log="", validation_output=None):
    """Full evidence bundle for the LLM fallback; None when deterministic
    evidence is unambiguous and no LLM call should happen."""
    reasons = llm_fallback_reasons(evidence)
    if not reasons:
        return None, reasons
    payload = {
        "request_id": f"issue-{issue}-run-{run_id}-attempt-{attempt}",
        "pkgbase": pkgbase,
        "reason": "package_intake",
        "session_key": f"issue-{issue}",
        "files": files,
        "upstream_evidence": json.dumps(evidence, ensure_ascii=False),
        "build_log_excerpt": str(build_log)[-8000:],
        "evidence_bundle": {
            "deterministic_gate": {
                "decision": "llm_fallback",
                "reasons": reasons,
                "note": ("Deterministic recipe generation and verification ran first. "
                         "Any returned patch is re-classified deterministically (no "
                         ".install/install=/replaces/provides/conflicts/backup changes, "
                         "no extra sources beyond verified evidence, no curl/wget "
                         "pipe-to-shell or network fetch in build/package, no setuid "
                         "chmod) and rejected autonomously; no human review."),
            },
            "naming_rule": NAMING_RULE,
            "catalog_state": catalog_state,
            "diff": diff or "new package: files are the deterministic candidate recipe; no prior catalog entry",
            "validation_output": validation_output or [
                # The hash is computed from the same download it would
                # "verify"; only a matching upstream manifest earns the
                # word verified. A manifest mismatch is a hard failure in
                # prepare-github, before any recipe is written.
                (f"asset SHA-256 verified against upstream checksum manifest "
                 f"{evidence.get('release_checksum_manifest')}: {evidence.get('asset_sha256', '')}"
                 if evidence.get("release_checksum_manifest") in CHECKSUM_MANIFESTS
                 else f"asset SHA-256 recorded (no matching upstream checksum manifest): "
                      f"{evidence.get('asset_sha256', '')}"),
                f"asset URL: {evidence.get('asset_url', '')}",
            ],
            # Upstream/issue text already travels isolated inside
            # upstream_evidence.untrusted_text; the router re-wraps it.
            "untrusted_text": {},
        },
    }
    return payload, reasons


def router_payload_command():
    """Workflow entry: write the router payload only if the deterministic
    ambiguity check calls for the LLM fallback. Prints the decision."""
    pkgbase = os.environ["PKGBASE"]
    evidence = json.loads(Path(os.environ["EVIDENCE_PATH"]).read_text(encoding="utf-8"))
    folder = ROOT / "packages" / pkgbase
    files = [{"path": f"packages/{pkgbase}/{name}",
              "content": (folder / name).read_text(encoding="utf-8")}
             for name in ("PKGBUILD", ".SRCINFO", "package.toml")]
    catalog_state = {
        "package_toml": files[2]["content"],
        "srcinfo": files[1]["content"],
        "existing_catalog_entry": False,
    }
    build_log_path = os.environ.get("BUILD_LOG_PATH", "")
    build_log = (Path(build_log_path).read_text(encoding="utf-8", errors="replace")
                 if build_log_path and Path(build_log_path).is_file() else "")
    payload, reasons = build_router_payload(
        pkgbase, os.environ.get("ISSUE_NUMBER", "0"), os.environ.get("RUN_ID", "local"),
        os.environ.get("RUN_ATTEMPT", "1"), evidence, files, catalog_state,
        build_log=build_log)
    if payload is None:
        print("deterministic recipe accepted; LLM fallback not needed")
        return
    Path(os.environ["OUTPUT_PATH"]).write_text(json.dumps(payload), encoding="utf-8")
    print("LLM fallback for ambiguous deterministic evidence: " + "; ".join(reasons))


def fields():
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if not event_path:
        raise SystemExit("GITHUB_EVENT_PATH is not set; this command runs inside the issue workflow")
    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    body = event.get("issue", {}).get("body") or ""
    result, current, lines = {}, None, []
    for line in body.splitlines():
        if line.startswith("### "):
            if current:
                result[current] = "\n".join(lines).strip()
            current, lines = line[4:].strip().lower(), []
        elif current:
            lines.append(line)
    if current:
        result[current] = "\n".join(lines).strip()
    bare = ""
    if not result.get("package name"):
        first = next((line.strip() for line in body.splitlines() if line.strip()), "")
        bare = first or str(event.get("issue", {}).get("title", "") or "").strip()
        bare = re.sub(r"(?i)^add package:\s*", "", bare).strip()
    values = {
        "pkgbase": result.get("package name", "") or bare,
        "source_type": result.get("source type", ""),
        "aur_name": result.get("aur package name", ""),
        "github_repo": result.get("github repository", ""),
        "release_asset": result.get("exact release asset filename", ""),
        "purpose": result.get("what should the package install?", ""),
        "notes": result.get("extra packaging notes", ""),
    }
    values = {key: "" if value in {"_No response_", "N/A"} else value
              for key, value in values.items()}
    if values["source_type"] == "Figure it out":
        values["source_type"] = ""
    # A form title left as "Add package: foo" with the name only in the
    # title still names the package.
    values["pkgbase"] = re.sub(r"(?i)^add package:\s*", "", values["pkgbase"]).strip()
    return values


def output(values):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        print(json.dumps(values))
        return
    with open(path, "a", encoding="utf-8") as file:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                raise SystemExit(f"unexpected multiline value: {key}")
            file.write(f"{key}={value}\n")


def _is_github_api_url(url):
    """Exact scheme+host check. A substring check would hand the token to
    api.github.com.evil.example or evil.example/?api.github.com."""
    parsed = urllib.parse.urlparse(str(url))
    return parsed.scheme == "https" and parsed.hostname == "api.github.com"


def github_headers(accept="application/vnd.github+json", url=None):
    """Authenticate GitHub API calls: an anonymous runner shares 60 requests/hour.

    The token is attached only for an exact https://api.github.com URL;
    callers that pass no URL get no token.
    """
    headers = {"Accept": accept, "User-Agent": "arch-binary-repo-intake/1"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if token and url is not None and _is_github_api_url(url):
        headers["Authorization"] = f"Bearer {token}"
    return headers


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never downgrade https to http, and never forward Authorization to a
    host other than api.github.com across a redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlparse(req.full_url)
        new = urllib.parse.urlparse(newurl)
        if old.scheme == "https" and new.scheme != "https":
            raise urllib.error.URLError(f"refusing https downgrade redirect to {newurl!r}")
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None and not _is_github_api_url(newurl):
            request.headers.pop("Authorization", None)
            request.unredirected_hdrs.pop("Authorization", None)
        return request


def _urlopen(request, timeout):
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    return opener.open(request, timeout=timeout)


def get_json(url):
    request = urllib.request.Request(url, headers=github_headers(url=url))
    with _urlopen(request, timeout=30) as response:
        return json.load(response)


def get_excerpt(url, limit=12000):
    request = urllib.request.Request(url, headers=github_headers("text/plain", url=url))
    with _urlopen(request, timeout=30) as response:
        return response.read(limit).decode("utf-8", errors="replace")


def hash_asset(url, expected_size, destination):
    if expected_size < 1 or expected_size > MAX_ASSET_BYTES:
        raise SystemExit("release asset is empty or over the 512 MiB intake limit")
    if urllib.parse.urlparse(str(url)).scheme != "https":
        raise SystemExit("release asset URL is not https")
    request = urllib.request.Request(url, headers={"User-Agent": "arch-binary-repo-intake/1"})
    digest, count = hashlib.sha256(), 0
    with _urlopen(request, timeout=60) as response, open(destination, "wb") as output_file:
        while chunk := response.read(1024 * 1024):
            count += len(chunk)
            if count > MAX_ASSET_BYTES:
                raise SystemExit("release asset exceeded the intake size limit")
            digest.update(chunk)
            output_file.write(chunk)
    if count != expected_size:
        raise SystemExit("downloaded asset size did not match GitHub metadata")
    return digest.hexdigest()


def checksum_manifest_status(manifest_text, asset_name, checksum):
    """'matched', 'mismatch', or 'absent' for one asset in a SHA256SUMS text.

    A manifest that names the asset with a different hash is the one real
    integrity alarm available here; callers must treat it as failure, not
    as "no manifest" and never as verified.
    """
    pattern = re.compile(r"([0-9a-fA-F]{64})\s+\*?" + re.escape(asset_name))
    for line in str(manifest_text or "").splitlines():
        entry = pattern.fullmatch(line.strip())
        if entry:
            return "matched" if entry.group(1).lower() == str(checksum).lower() else "mismatch"
    return "absent"


def bounded_command_output(args, limit, timeout_seconds=20):
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    output = bytearray()
    deadline = time.monotonic() + timeout_seconds
    try:
        while len(output) < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                raise TimeoutError(f"archive inspection timed out: {args[0]}")
            chunk = os.read(process.stdout.fileno(), min(4096, limit - len(output)))
            if not chunk:
                break
            output.extend(chunk)
        truncated = len(output) == limit
        if process.poll() is None:
            process.kill()
        status = process.wait(timeout=2)
    except BaseException:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise
    if status != 0 and not truncated:
        raise subprocess.CalledProcessError(status, args)
    return output.decode("utf-8", errors="replace"), truncated


ARCH_METADATA_MEMBERS = (".PKGINFO", ".BUILDINFO", ".MTREE", ".INSTALL", ".Changelog")
RELATION_FIELDS = (
    ("depends", "depends", "depends"),
    ("optdepends", "optdepends", "optdepends"),
    ("provides", "provides", "provides"),
    ("conflict", "conflicts", "conflicts"),
    ("replaces", "replaces", "replaces"),
    ("backup", "backup", "backup"),
)


def shell_quote(value):
    return "'" + str(value).replace("'", "'\\''") + "'"


def one_line(value):
    return " ".join(str(value).split())


def template_tracking_patterns(asset_name, url, tag, version):
    """Template BOTH tag and version occurrences in asset/URL patterns.

    A download URL contains the tag in its path and often the bare
    version in the asset filename; templating only one leaves a literal
    version that points the next update at the old file.
    """
    def template(text):
        out = text
        if tag and tag in out:
            out = out.replace(tag, "{tag}")
        if version and version != tag and version in out:
            out = out.replace(version, "{pkgver}")
        return out if out != text else None
    return template(asset_name), template(url)


def skip_aur_reference(env=None):
    env = os.environ if env is None else env
    return env.get("INTAKE_SKIP_AUR_REFERENCE", "").strip().lower() in {"1", "true", "yes"}


def _validate_recipe_inputs(pkgbase, version, repo, source_name, source, checksum):
    """Fail closed on fields that are interpolated into PKGBUILD/.SRCINFO."""
    if not NAME.fullmatch(str(pkgbase)):
        raise ValueError(f"invalid pkgbase: {pkgbase!r}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+]{0,99}", str(version)):
        raise ValueError(f"invalid pkgver: {version!r}")
    if not REPO.fullmatch(str(repo)):
        raise ValueError(f"invalid repository: {repo!r}")
    if not ASSET_NAME.fullmatch(str(source_name)):
        raise ValueError(f"invalid source filename: {source_name!r}")
    if not str(source) or re.search(r"[\s\x00-\x1f\x7f]", str(source)):
        raise ValueError("invalid source (whitespace/control characters)")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(checksum)):
        raise ValueError("invalid sha256 checksum")


def _launcher_link(launcher):
    """ln line with both paths quoted; the name is never trusted raw."""
    name = str(launcher.get("name", ""))
    target = str(launcher.get("target", ""))
    if not name or "/" in name or re.search(r"[\x00-\x1f\x7f]", name + target):
        raise ValueError(f"invalid launcher: {launcher!r}")
    return (f"  ln -sf {shell_quote(target)} "
            f"\"$pkgdir\"/{shell_quote('usr/bin/' + name)}\n")


def array_field(name, values):
    if not values:
        return ""
    return f"{name}=(" + " ".join(shell_quote(item) for item in values) + ")"


def with_relation(values, item):
    return values if item in values else values + [item]


# Upstream .PKGINFO is the least trusted input in the pipeline. Its relations
# are never copied verbatim into a signed recipe: replaces is dropped
# outright, provides/conflicts may only name the package itself, backup may
# only name files actually in the payload, and every token must match the
# package-name grammar. Anything dropped is recorded as a relation issue,
# which triggers the LLM fallback instead of a silent deterministic accept.
CORE_PACKAGE_NAMES = {
    "pacman", "pacman-mirrorlist", "archlinux-keyring", "linux", "linux-lts",
    "linux-zen", "linux-hardened", "systemd", "systemd-libs", "glibc",
    "gcc-libs", "bash", "coreutils", "filesystem", "base", "base-devel",
    "mkinitcpio", "grub", "sudo", "shadow", "util-linux", "openssl",
    "curl", "ca-certificates", "dbus", "kmod", "e2fsprogs", "glib2",
}
_RELATION_TOKEN = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9@._+-]{0,63})(?:(>=|<=|=|>|<)([A-Za-z0-9][A-Za-z0-9@._+:-]{0,99}))?$")
_OPTDEPEND_TOKEN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9@._+-]{0,63})(?::\s*.+)?$")


def _relation_name(value):
    match = _RELATION_TOKEN.fullmatch(one_line(value))
    return match.group(1) if match else None


def validate_relations(metadata, pkgbase, payload_paths=(), validated_backup=()):
    """Return (relations, issues): sanitised .PKGINFO relations for a recipe."""
    upstream_name = one_line(metadata.get("pkgname") or "")
    self_names = {name for name in (upstream_name, pkgbase) if NAME.fullmatch(name or "")}
    issues = []
    if upstream_name and not NAME.fullmatch(upstream_name):
        issues.append(f"upstream pkgname {upstream_name!r} is not a valid package name")
    relations = {}
    for key, _, _ in RELATION_FIELDS:
        values = [one_line(item) for item in metadata.get(key) or [] if one_line(item)]
        kept = []
        for value in values:
            if key == "replaces":
                name = _relation_name(value)
                if name not in self_names:
                    issues.append(
                        f"dropped upstream replaces={value!r}"
                        + (" (core package)" if name in CORE_PACKAGE_NAMES else ""))
                continue
            if key in ("provides", "conflict"):
                name = _relation_name(value)
                if name is None:
                    issues.append(f"dropped invalid upstream {key}={value!r}")
                elif name in CORE_PACKAGE_NAMES and name not in self_names:
                    issues.append(f"rejected upstream {key} naming core package {name!r}")
                elif name not in self_names:
                    issues.append(f"dropped upstream {key}={value!r} (not the package itself)")
                elif value not in kept:
                    kept.append(value)
                continue
            if key == "backup":
                path = value.lstrip("/")
                if (path != value or ".." in Path(path).parts
                        or re.search(r"[\s\x00-\x1f\x7f$`\"'\\]", path)):
                    issues.append(f"dropped unsafe upstream backup={value!r}")
                elif path in payload_paths or path in validated_backup:
                    if path not in kept:
                        kept.append(path)
                else:
                    issues.append(f"dropped upstream backup={value!r} (not in payload)")
                continue
            if key == "optdepends":
                if _OPTDEPEND_TOKEN.fullmatch(value):
                    if value not in kept:
                        kept.append(value)
                else:
                    issues.append(f"dropped invalid upstream optdepends={value!r}")
                continue
            # depends: core names are fine here (depending on pacman is
            # legitimate); only the grammar is enforced.
            if _relation_name(value) is not None:
                if value not in kept:
                    kept.append(value)
            else:
                issues.append(f"dropped invalid upstream depends={value!r}")
        relations[key] = kept
    return relations, issues


def summarize_arch_package(pkginfo_text, members, truncated=False):
    single_fields = {"pkgname", "pkgbase", "pkgver", "pkgdesc", "url", "arch"}
    repeated_fields = {"license", "depend", "optdepend", "backup", "provides", "conflict", "replaces"}
    metadata = {}
    for line in pkginfo_text.splitlines():
        key, separator, value = line.partition(" = ")
        if not separator:
            continue
        if key in single_fields:
            metadata.setdefault(key, value)
        elif key in repeated_fields:
            target_key = {"depend": "depends", "optdepend": "optdepends"}.get(key, key)
            metadata.setdefault(target_key, []).append(value)
    if not metadata.get("pkgname") or not metadata.get("pkgver"):
        raise ValueError("upstream Arch package metadata lacks pkgname or pkgver")
    if truncated:
        raise ValueError("upstream Arch package file list exceeded the inspection limit")

    paths = []
    top_level = set()
    notable = []
    for raw_path in members:
        path = raw_path.strip().removeprefix("./")
        if not path or path.endswith("/"):
            continue
        parts = Path(path).parts
        if path.startswith("/") or ".." in parts:
            raise ValueError(f"unsafe archive member path: {path}")
        paths.append(path)
        top_level.add(parts[0])
        suffix = Path(path).suffix.lower()
        if (path.startswith(("etc/", "usr/bin/", "usr/share/applications/", "usr/share/icons/")) or
                path.startswith("opt/") and "/bin/" in path or "/licenses/" in path or
                suffix in {".desktop", ".service", ".conf", ".install"} or
                Path(path).name.upper() in {"LICENSE", "COPYING"}):
            notable.append(path)
    excluded_metadata = sorted({Path(raw.strip().removeprefix("./")).name for raw in members
                               if Path(raw.strip().removeprefix("./")).name in ARCH_METADATA_MEMBERS})
    arch = one_line(metadata.get("arch") or "")
    if arch and arch not in {"x86_64", "any"}:
        raise ValueError(f"upstream Arch package is for {arch}, not x86_64")
    relations, relation_issues = validate_relations(
        metadata, one_line(metadata.get("pkgname") or ""), payload_paths=set(paths))
    for key, _, _ in RELATION_FIELDS:
        if relations[key]:
            metadata[key] = relations[key]
        else:
            metadata.pop(key, None)
    return {
        "metadata": metadata,
        "relation_issues": relation_issues,
        "validated_backup": relations["backup"],
        "member_count": len(paths),
        "top_level_paths": sorted(top_level)[:50],
        "notable_paths": notable[:150],
        "notable_paths_truncated": len(notable) > 150,
        "members_truncated": False,
        "excluded_metadata_members": excluded_metadata,
        "electron_bundle": (any(path.endswith("resources/app.asar") for path in paths)
                            or any(Path(path).name == "chrome-sandbox" for path in paths)),
    }


def inspect_arch_package(archive_path):
    pkginfo, pkginfo_truncated = bounded_command_output(
        ["bsdtar", "-xOf", str(archive_path), ".PKGINFO"], 64 * 1024
    )
    if pkginfo_truncated:
        raise ValueError("upstream .PKGINFO exceeded the inspection limit")
    listing, listing_truncated = bounded_command_output(
        ["bsdtar", "-tf", str(archive_path)], 1024 * 1024
    )
    members = listing.splitlines()
    return summarize_arch_package(pkginfo, members, truncated=listing_truncated)


DEBIAN_TO_ARCH_DEPENDENCIES = {
    "libgtk-3-0": "gtk3",
    "libgtk-4-1": "gtk4",
    "libnotify4": "libnotify",
    "libnss3": "nss",
    "libnspr4": "nspr",
    "libxss1": "libxss",
    "libxtst6": "libxtst",
    "libatspi2.0-0": "at-spi2-core",
    "libuuid1": "util-linux",
    "libsecret-1-0": "libsecret",
    "libappindicator3-1": "libappindicator-gtk3",
    "libappindicator1": "libappindicator-gtk3",
    "libasound2": "alsa-lib",
    "libgbm1": "mesa",
    "libdrm2": "libdrm",
    "libxkbcommon0": "libxkbcommon",
    "libcups2": "cups",
    "libpango-1.0-0": "pango",
    "libcairo2": "cairo",
    "libglib2.0-0": "glib2",
    "libdbus-1-3": "dbus",
    "libgcc-s1": "gcc-libs",
    "libgcc1": "gcc-libs",
    "libstdc++6": "gcc-libs",
    "libudev1": "systemd-libs",
    "libexpat1": "expat",
    "libffi8": "libffi",
    "libpcre2-8-0": "pcre2",
    "libfontconfig1": "fontconfig",
    "libfreetype6": "freetype2",
    "libx11-6": "libx11",
    "libxcb1": "libxcb",
    "libxcomposite1": "libxcomposite",
    "libxdamage1": "libxdamage",
    "libxfixes3": "libxfixes",
    "libxrandr2": "libxrandr",
    "libxi6": "libxi",
    "libgl1": "libglvnd",
    "libegl1": "libglvnd",
    "zlib1g": "zlib",
    "liblzma5": "xz",
    "libselinux1": "libselinux",
    "xdg-utils": "xdg-utils",
    "ca-certificates": "ca-certificates",
}


def desktop_exec_target(desktop_text):
    """Resolve the absolute Exec= path a desktop entry launches, when there is one."""
    for line in desktop_text.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key.strip() != "Exec":
            continue
        command = value.strip().split()
        if command and command[0].startswith("/"):
            return command[0]
    return ""


def summarize_deb_package(control_text, data_member, members, truncated=False, desktop_text=""):
    control, key = {}, None
    for line in control_text.splitlines():
        if line.startswith((" ", "\t")) and key:
            control[key] = (control[key] + " " + line.strip()).strip()
            continue
        name, separator, value = line.partition(":")
        if separator:
            key = name.strip().lower()
            control[key] = value.strip()
    if not control.get("package") or not control.get("version"):
        raise ValueError("upstream .deb control metadata lacks Package or Version")
    if truncated:
        raise ValueError("upstream .deb file list exceeded the inspection limit")

    dependencies, recommends, unmapped = [], [], []
    for field, target in (("depends", dependencies), ("recommends", recommends)):
        for entry in control.get(field, "").split(","):
            entry = entry.strip()
            if not entry:
                continue
            name = re.split(r"[\s(]", entry, maxsplit=1)[0].strip()
            mapped = DEBIAN_TO_ARCH_DEPENDENCIES.get(name) if "|" not in entry else None
            if not mapped:
                if name and name not in unmapped:
                    unmapped.append(name)
            elif mapped not in target:
                target.append(mapped)

    paths, top_level, notable, has_sandbox = [], set(), [], False
    for raw_path in members:
        path = raw_path.strip().removeprefix("./")
        if not path or path.endswith("/"):
            continue
        parts = Path(path).parts
        if path.startswith("/") or ".." in parts:
            raise ValueError(f"unsafe archive member path: {path}")
        paths.append(path)
        top_level.add(parts[0])
        if Path(path).name == "chrome-sandbox":
            has_sandbox = True
        if (path.startswith(("usr/bin/", "usr/share/applications/", "usr/share/icons/"))
                or path.endswith((".desktop", ".service"))
                or ("/bin/" in path and "/resources/" not in path)):
            notable.append(path)
    return {
        "control": {name: control.get(name, "") for name in
                    ("package", "version", "architecture", "depends", "recommends", "homepage", "license", "description")},
        "data_member": data_member,
        "depends": dependencies,
        "recommends": recommends,
        "unmapped_debian_dependencies": unmapped,
        "member_count": len(paths),
        "top_level_paths": sorted(top_level)[:20],
        "notable_paths": notable[:40],
        "electron_bundle": any(path.endswith("resources/app.asar") for path in paths) or has_sandbox,
        "bundled_chrome_sandbox": has_sandbox,
        "desktop_exec": desktop_exec_target(desktop_text),
    }


def inspect_deb_package(archive_path):
    listing, listing_truncated = bounded_command_output(["bsdtar", "-tf", str(archive_path)], 64 * 1024)
    members = [line.strip() for line in listing.splitlines() if line.strip()]
    control_member = next((name for name in members if name.startswith("control.tar")), "")
    data_member = next((name for name in members if name.startswith("data.tar")), "")
    if listing_truncated or not control_member or not data_member:
        raise ValueError("upstream .deb lacks a readable control.tar or data.tar member")
    with tempfile.TemporaryDirectory(prefix="deb-inspect-") as temporary:
        subprocess.run(["bsdtar", "-xf", str(archive_path), "-C", temporary, control_member, data_member],
                       check=True, capture_output=True)
        control, control_truncated = bounded_command_output(
            ["bsdtar", "-xOf", str(Path(temporary) / control_member), "./control"], 64 * 1024)
        if control_truncated:
            raise ValueError("upstream .deb control metadata exceeded the inspection limit")
        data_path = Path(temporary) / data_member
        listing, data_truncated = bounded_command_output(["bsdtar", "-tf", str(data_path)], 1024 * 1024)
        desktop_text = ""
        entry = next((line.strip() for line in listing.splitlines()
                      if line.strip().startswith("./usr/share/applications/") and line.strip().endswith(".desktop")), "")
        if entry:
            desktop_text, _ = bounded_command_output(["bsdtar", "-xOf", str(data_path), entry], 8 * 1024)
    return summarize_deb_package(control, data_member, listing.splitlines(),
                                 truncated=data_truncated, desktop_text=desktop_text)


def render_deb_recipe(pkgbase, version, repo, source_name, source, checksum, deb_evidence, launcher=None, fallback_description='', fallback_license=''):
    """Repackage a .deb payload so the package never ships the .deb itself."""
    _validate_recipe_inputs(pkgbase, version, repo, source_name, source, checksum)
    control = deb_evidence["control"]
    description = one_line(control.get("description") or fallback_description or f"Candidate package for {pkgbase}")[:200]
    url = one_line(control.get("homepage") or f"https://github.com/{repo}")
    licenses = [one_line(control["license"])] if control.get("license") else [one_line(fallback_license) or "custom"]
    optional = [f"{name}: recommended by upstream" for name in deb_evidence["recommends"]]
    pkgbuild_lines = [
        f"pkgname={shell_quote(pkgbase)}",
        f"pkgver={shell_quote(version)}",
        "pkgrel=1",
        f"pkgdesc={shell_quote(description)}",
        "arch=('x86_64')",
        f"url={shell_quote(url)}",
        array_field("license", licenses),
        array_field("depends", deb_evidence["depends"]),
        array_field("optdepends", optional),
        f"source=({shell_quote(source)})",
        f"sha256sums=({shell_quote(checksum)})",
        f"noextract=({shell_quote(source_name)})",
        "options=('!strip' '!debug')",
    ]
    pkgbuild = "\n".join(line for line in pkgbuild_lines if line)
    pkgbuild += (
        "\n\npackage() {\n"
        "  local member\n"
        f"  for member in $(ar t \"$srcdir/{source_name}\" | grep '^data\\.tar'); do\n"
        f"    ar p \"$srcdir/{source_name}\" \"$member\" | bsdtar -xpf - -C \"$pkgdir\"\n"
        "  done\n"
        + ("  install -d \"$pkgdir/usr/bin\"\n"
           + _launcher_link(launcher) if launcher else "")
        + "}\n"
    )
    srcinfo_lines = [
        f"pkgbase = {pkgbase}",
        f"\tpkgdesc = {description}",
        f"\tpkgver = {version}",
        "\tpkgrel = 1",
        f"\turl = {url}",
        "\tarch = x86_64",
        *[f"\tlicense = {item}" for item in licenses],
        *[f"\tdepends = {item}" for item in deb_evidence["depends"]],
        *[f"\toptdepends = {item}" for item in optional],
        f"\tsource = {source}",
        f"\tsha256sums = {checksum}",
        f"\tnoextract = {source_name}",
        "\toptions = !strip",
        "\toptions = !debug",
        "",
        f"pkgname = {pkgbase}",
    ]
    return pkgbuild, "\n".join(srcinfo_lines) + "\n"


def render_generic_recipe(pkgbase, version, repo, asset_name, source, checksum, fallback_description='', fallback_license=''):
    _validate_recipe_inputs(pkgbase, version, repo, asset_name, source, checksum)
    description = one_line(fallback_description)[:200] or f"Candidate package for {pkgbase}"
    license_name = one_line(fallback_license) or "custom"
    pkgbuild = (
        f"pkgname={shell_quote(pkgbase)}\npkgver={shell_quote(version)}\npkgrel=1\n"
        f"pkgdesc={shell_quote(description)}\n"
        f"arch=('x86_64')\nurl={shell_quote(f'https://github.com/{repo}')}\n"
        f"license=({shell_quote(license_name)})\nsource=({shell_quote(source)})\n"
        f"sha256sums=({shell_quote(checksum)})\n\npackage() {{\n"
        f"  install -d \"$pkgdir/opt/{pkgbase}\"\n"
        f"  bsdtar -xf \"$srcdir/{asset_name}\" -C \"$pkgdir/opt/{pkgbase}\"\n}}\n"
    )
    srcinfo = (
        f"pkgbase = {pkgbase}\n\tpkgdesc = {description}\n\tpkgver = {version}\n\tpkgrel = 1\n"
        f"\turl = https://github.com/{repo}\n\tarch = x86_64\n\tlicense = {license_name}\n\tsource = {source}\n"
        f"\tsha256sums = {checksum}\n\npkgname = {pkgbase}\n"
    )
    return pkgbuild, srcinfo


def render_arch_package_recipe(pkgbase, version, repo, source_name, source, checksum, archive_evidence, launcher=None, fallback_description='', fallback_license=''):
    """Repackage a verified upstream Arch package instead of nesting its own metadata files.

    The source keeps a version-independent local file name so release updates only
    need to rewrite the URL and checksum.
    """
    _validate_recipe_inputs(pkgbase, version, repo, source_name, source, checksum)
    metadata = archive_evidence["metadata"]
    description = one_line(metadata.get("pkgdesc") or fallback_description or f"Candidate package for {pkgbase}")[:200]
    url = one_line(metadata.get("url") or f"https://github.com/{repo}")
    licenses = [one_line(item) for item in metadata.get("license") or []] or [one_line(fallback_license) or "custom"]
    upstream_name = one_line(metadata.get("pkgname") or "")
    # Re-validate at the render boundary even if evidence was hand-built:
    # upstream replaces/conflicts/provides/backup never reach the recipe
    # verbatim (see validate_relations).
    relations, _issues = validate_relations(
        metadata, pkgbase,
        payload_paths=set(archive_evidence.get("notable_paths") or []),
        validated_backup=archive_evidence.get("validated_backup") or ())
    if upstream_name and upstream_name != pkgbase and NAME.fullmatch(upstream_name):
        relations["provides"] = with_relation(relations["provides"], upstream_name)
        relations["conflict"] = with_relation(relations["conflict"], upstream_name)
    pkgbuild_lines = [
        f"pkgname={shell_quote(pkgbase)}",
        f"pkgver={shell_quote(version)}",
        "pkgrel=1",
        f"pkgdesc={shell_quote(description)}",
        "arch=('x86_64')",
        f"url={shell_quote(url)}",
        array_field("license", licenses),
        *[array_field(name, relations[key]) for key, name, _ in RELATION_FIELDS],
        f"source=({shell_quote(source)})",
        f"sha256sums=({shell_quote(checksum)})",
        f"noextract=({shell_quote(source_name)})",
        "options=('!strip' '!debug')",
    ]
    excludes = " ".join(f"--exclude={shell_quote(member)}" for member in ARCH_METADATA_MEMBERS)
    pkgbuild = "\n".join(line for line in pkgbuild_lines if line)
    pkgbuild += (
        "\n\npackage() {\n"
        f"  bsdtar -xf \"$srcdir/{source_name}\" -C \"$pkgdir\" {excludes}\n"
        + ("  install -d \"$pkgdir/usr/bin\"\n"
           + _launcher_link(launcher) if launcher else "")
        + "}\n"
    )
    srcinfo_lines = [
        f"pkgbase = {pkgbase}",
        f"\tpkgdesc = {description}",
        f"\tpkgver = {version}",
        "\tpkgrel = 1",
        f"\turl = {url}",
        "\tarch = x86_64",
        *[f"\tlicense = {item}" for item in licenses],
        *[f"\t{label} = {item}" for key, _, label in RELATION_FIELDS for item in relations[key]],
        f"\tsource = {source}",
        f"\tsha256sums = {checksum}",
        f"\tnoextract = {source_name}",
        "\toptions = !strip",
        "\toptions = !debug",
        "",
        f"pkgname = {pkgbase}",
    ]
    return pkgbuild, "\n".join(srcinfo_lines) + "\n"


def load_script_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load scripts/{filename}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def trim_elf_summary(summary, limit=8):
    """Keep the ELF evidence small enough for the bounded router request."""
    if not isinstance(summary, dict):
        return {"available": False, "reason": "payload analysis returned no summary"}
    entries = summary.get("elf_count", 0)
    trimmed = {
        "elf_count": entries,
        "binaries": list(summary.get("binaries") or [])[:limit],
        "needed": list(summary.get("needed") or [])[: limit * 2],
        "bundled_libraries": list(summary.get("bundled_libraries") or [])[:limit],
        "system_libraries": list(summary.get("system_libraries") or [])[:limit],
        "unresolved": list(summary.get("unresolved") or [])[:limit],
        "foreign_count": summary.get("foreign_count", 0),
        "foreign_elves": list(summary.get("foreign_elves") or [])[:limit],
    }
    if summary.get("available") is False:
        return {"available": False, "reason": summary.get("reason", "payload analysis unavailable")}
    return trimmed


def launcher_for(archive_evidence, deb_evidence, elf_evidence, pkgbase):
    """Describe a /usr/bin launcher when the payload ships no bin entry of its own.

    Electron and .deb payloads often launch only through a desktop file. A command
    name is part of the user-facing contract, so point one at the entry point the
    payload already has instead of inventing a wrapper.
    """
    members = list((archive_evidence or {}).get("top_level_paths") or [])
    members += list((archive_evidence or {}).get("notable_paths") or [])
    members += list((deb_evidence or {}).get("notable_paths") or [])
    if any(str(path).startswith("usr/bin/") for path in members):
        return None
    binaries = [item for item in ((elf_evidence or {}).get("binaries") or []) if isinstance(item, dict)]
    executables = {"/" + str(item.get("path", "")).lstrip("/"): item for item in binaries}
    exec_target = (deb_evidence or {}).get("desktop_exec", "")
    if exec_target and exec_target in executables:
        entry = executables[exec_target]
    else:
        helpers = ("chrome-sandbox", "chrome_crashpad_handler", "chrome-crashpad-handler", "app.asar")
        app = pkgbase.removesuffix("-bin")
        preferred = [item for item in binaries
                     if Path(str(item.get("path", ""))).name in {app, app.removesuffix("-bin")}]
        preferred = preferred or [item for item in binaries
                                  if not any(marker in str(item.get("path", "")) for marker in helpers)
                                  and not Path(str(item.get("path", ""))).name.startswith("lib")]
        candidates = preferred or binaries
        if not candidates:
            return None
        entry = min(candidates, key=lambda item: len(str(item.get("path", ""))))
    target = "/" + str(entry["path"]).lstrip("/")
    if re.search(r"[\x00-\x1f\x7f]", target):
        return None
    name = Path(target).name
    # The basename is upstream-controlled and lands in a generated PKGBUILD:
    # anything that is not a plain package-name token falls back to the
    # pkgbase-derived command name (renderers quote it regardless).
    if (not name or name.startswith("lib") or name == pkgbase.removesuffix("-bin")
            or not NAME.fullmatch(name)):
        name = pkgbase.removesuffix("-bin")
    if not name or name == pkgbase or not NAME.fullmatch(name):
        return None
    return {"name": name, "target": target}


def artifact_ranking_note(result, requested):
    """Say so when the release ships something better than the requested asset."""
    selected = (result or {}).get("selected") or {}
    name = selected.get("name")
    if not name or name == requested:
        return None
    reason = selected.get("reason") or "ranked higher"
    return f"a higher-ranked artifact is available: {name} ({reason}); the request named {requested}"


def extract_payload(archive_path, destination, deb_evidence=None):
    if deb_evidence:
        data_member = deb_evidence["data_member"]
        inner = Path(destination) / "payload-data.tar"
        with open(inner, "wb") as handle:
            subprocess.run(["bsdtar", "-xOf", str(archive_path), data_member],
                           stdout=handle, stderr=subprocess.DEVNULL, check=True, timeout=180)
        subprocess.run(["bsdtar", "-xf", str(inner), "-C", str(destination)],
                       check=True, capture_output=True, timeout=180)
        inner.unlink(missing_ok=True)
        return
    subprocess.run(["bsdtar", "-xf", str(archive_path), "-C", str(destination),
                    *[f"--exclude={member}" for member in ARCH_METADATA_MEMBERS]],
                   check=True, capture_output=True, timeout=180)


def inspect_tar_archive(archive_path):
    """Describe a generic upstream archive's layout so a recipe can model it."""
    listing, truncated = bounded_command_output(["bsdtar", "-tf", str(archive_path)], 2 * 1024 * 1024)
    if truncated:
        raise ValueError("upstream archive listing exceeded the inspection limit")
    module = load_script_module("archive_layout", "archive_layout.py")
    layout = module.classify_layout(listing.splitlines())
    layout["members_truncated"] = False
    return layout


def inspect_payload_elves(archive_path, asset_size, deb_evidence=None, limit=256 * 1024 * 1024):
    """Inventory payload binaries without unpacking anything the model would trust blindly."""
    if asset_size > limit:
        return {"available": False, "reason": f"asset exceeds the {limit // (1024 * 1024)} MiB ELF inspection limit"}
    try:
        module = load_script_module("inspect_elf", "inspect-elf.py")
    except (OSError, ImportError) as error:
        return {"available": False, "reason": f"ELF analyzer unavailable: {error}"}
    with tempfile.TemporaryDirectory(prefix="elf-evidence-") as temporary:
        try:
            extract_payload(archive_path, temporary, deb_evidence)
        except (OSError, subprocess.SubprocessError, subprocess.TimeoutExpired) as error:
            return {"available": False, "reason": f"payload extraction failed: {error}"}
        try:
            summary = module.summarize_payload(temporary)
        except (OSError, ValueError, subprocess.SubprocessError, subprocess.TimeoutExpired) as error:
            return {"available": False, "reason": f"payload analysis failed: {error}"}
    return trim_elf_summary(summary)


def resolve_request(pkgbase):
    """Resolve a name-only request through the standalone resolver."""
    module = load_script_module("resolve_package", "resolve-package.py")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    return module.resolve(pkgbase, token=token)


def _resolver_module():
    return load_script_module("resolve_package", "resolve-package.py")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in {"fields", "prepare-github", "router-payload"}:
        raise SystemExit("usage: package-intake.py fields|prepare-github|router-payload")
    if sys.argv[1] == "router-payload":
        router_payload_command()
        return
    request = fields()
    # The authorize job already resolved the request and announced the
    # choice on the issue; prepare-github must build that exact choice,
    # not re-resolve and possibly pick a different source.
    for env_key, field in (("INTAKE_SOURCE_TYPE", "source_type"),
                           ("INTAKE_AUR_NAME", "aur_name"),
                           ("INTAKE_REPO", "github_repo"),
                           ("INTAKE_ASSET", "release_asset")):
        if os.environ.get(env_key):
            request[field] = os.environ[env_key]
    if os.environ.get("INTAKE_ASSET_OVERRIDE"):
        request["release_asset"] = os.environ["INTAKE_ASSET_OVERRIDE"]
    if request["source_type"] in {"aur", "github"}:
        request["source_type"] = "AUR package" if request["source_type"] == "aur" else "GitHub release asset"
    pkgbase = os.environ.get("INTAKE_PKGBASE") or request["pkgbase"]
    resolution_reason = ""
    # Hint precedence: an explicitly filled hint is the requester overriding
    # the automatic choice, so it wins over name search.
    if not request["source_type"]:
        if request["github_repo"]:
            request["source_type"] = "GitHub release asset"
            if not pkgbase.endswith("-bin"):
                pkgbase = _resolver_module().normalise(pkgbase) + "-bin"
            resolution_reason = f"repository hint {request['github_repo']} given in the request"
        elif request["aur_name"]:
            request["source_type"] = "AUR package"
            pkgbase = request["aur_name"]
            resolution_reason = f"AUR hint {request['aur_name']} given in the request"
    if not request["source_type"]:
        # Name-only: normalise human names ("pulse download manager") and
        # drop a trailing -bin for the search, then let the resolver choose.
        query = _resolver_module().normalise(pkgbase)
        if query.endswith("-bin"):
            query = query[:-4]
        if not query:
            raise SystemExit("invalid package name")
        resolution = resolve_request(query)
        kind = resolution.get("source_type")
        if kind == "aur":
            pkgbase = resolution["pkgbase"]
            request.update({"source_type": "AUR package", "aur_name": pkgbase})
        elif kind == "github":
            pkgbase = resolution["pkgbase"]
            request.update({"source_type": "GitHub release asset",
                            "github_repo": resolution.get("github_repo", ""),
                            "release_asset": request["release_asset"] or resolution.get("asset_name", "")})
        else:
            raise SystemExit(f"no source found for {pkgbase!r}: {resolution.get('reason', '')}")
        resolution_reason = resolution.get("reason", "")
        print(f"resolved {pkgbase}: {resolution_reason}", file=sys.stderr)
    if not NAME.fullmatch(pkgbase):
        raise SystemExit("invalid package name")
    existing = "true" if (ROOT / "packages" / pkgbase).is_dir() else "false"
    if request["source_type"] == "AUR package":
        aur = request["aur_name"] or pkgbase
        if not NAME.fullmatch(aur) or aur != pkgbase:
            raise SystemExit("for AUR intake, package name must equal the AUR package name")
        output({"pkgbase": pkgbase, "source_type": "aur", "aur_name": aur,
                "resolved_repo": "", "resolved_asset": "",
                "resolution_reason": resolution_reason, "existing": existing})
        return
    if request["source_type"] != "GitHub release asset":
        raise SystemExit("choose AUR package or GitHub release asset, or leave the source on Figure it out")
    if not pkgbase.endswith("-bin"):
        raise SystemExit("package name must end in -bin for an upstream binary release. " + NAMING_RULE)
    repo, asset_name = request["github_repo"], request["release_asset"]
    if repo and not REPO.fullmatch(repo):
        raise SystemExit("GitHub repository must be owner/repository")
    if asset_name and not ASSET_NAME.fullmatch(asset_name):
        raise SystemExit("give a bare asset filename, or leave it blank to let the pipeline choose")
    if not repo or not asset_name:
        if repo:
            candidate = _resolver_module().candidate_for_repo(
                repo, token=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
            if not candidate:
                raise SystemExit(f"no usable GitHub release asset found in {repo}")
            asset_name = asset_name or candidate["asset_name"]
            resolution_reason = resolution_reason or candidate.get("reason", "")
        else:
            resolution = resolve_request(pkgbase[:-4])
            repo, asset_name = resolution.get("github_repo", ""), asset_name or resolution.get("asset_name", "")
            resolution_reason = resolution_reason or resolution.get("reason", "")
            if not repo or not asset_name:
                raise SystemExit(
                    "could not resolve a GitHub release for this name: "
                    f"{resolution.get('reason') or 'no candidate found'}")
    # Re-validate whatever resolution produced, not just what the request
    # named: resolver output becomes a filesystem path and recipe text.
    if not REPO.fullmatch(repo or ""):
        raise SystemExit("resolved GitHub repository must be owner/repository")
    if not ASSET_NAME.fullmatch(asset_name or ""):
        raise SystemExit("resolved asset is not a bare asset filename")
    output({"pkgbase": pkgbase, "source_type": "github", "aur_name": "",
            "resolved_repo": repo, "resolved_asset": asset_name,
            "resolution_reason": resolution_reason, "existing": existing})
    if sys.argv[1] == "fields":
        return
    destination = ROOT / "packages" / pkgbase
    if destination.exists():
        raise SystemExit(f"package already exists: {pkgbase}")
    aur_query = urllib.parse.urlencode({"v": "5", "type": "info", "arg[]": pkgbase})
    aur_request = urllib.request.Request(f"https://aur.archlinux.org/rpc/?{aur_query}", headers={"User-Agent": "arch-binary-repo-intake/1"})
    with urllib.request.urlopen(aur_request, timeout=20) as response:
        aur_results = json.load(response).get("results", [])
    aur_reference = (not skip_aur_reference()) and any(item.get("PackageBase") == pkgbase for item in aur_results)
    if aur_reference:
        subprocess.run([sys.executable, str(ROOT / "scripts" / "add-aur-package.py"), pkgbase], check=True)
    releases = get_json(f"https://api.github.com/repos/{repo}/releases?per_page=30")
    release = next((item for item in releases if not item.get("draft") and not item.get("prerelease")), None)
    if not release:
        raise SystemExit("no published stable GitHub release found")
    asset = next((item for item in release.get("assets", []) if item.get("name") == asset_name), None)
    if not asset:
        raise SystemExit("exact requested asset is absent from the latest stable release")
    tag = release.get("tag_name", "")
    if not re.fullmatch(r"[A-Za-z0-9@._+-]{1,100}", tag):
        raise SystemExit("latest release tag contains unsupported characters")
    version_format = "v-dash-to-dot" if tag.startswith("v") and "-" in tag[1:] else "v-strip"
    version = tag[1:].replace("-", ".") if version_format == "v-dash-to-dot" else tag[1:] if tag.startswith("v") else tag
    tag_pkgver, tag_pkgrel = load_script_module("archive_layout", "archive_layout.py").release_pkgver(tag)
    if not NAME.fullmatch(version):
        raise SystemExit("release tag cannot be represented as a safe package version")
    archive_evidence = deb_evidence = tar_evidence = elf_evidence = None
    with tempfile.TemporaryDirectory(prefix="package-intake-") as temporary:
        archive_path = Path(temporary) / asset_name
        if archive_path.parent != Path(temporary):
            raise SystemExit("resolved asset name escapes the intake directory")
        checksum = hash_asset(asset["browser_download_url"], int(asset["size"]), archive_path)
        if re.search(r"(?:\.pkg\.tar\.(?:zst|xz|gz|bz2)|\.pacman)$", asset_name):
            try:
                archive_evidence = inspect_arch_package(archive_path)
            except (OSError, ValueError, subprocess.SubprocessError, TimeoutError) as error:
                raise SystemExit(f"could not safely inspect upstream Arch package: {error}") from error
        elif asset_name.endswith(".deb"):
            try:
                deb_evidence = inspect_deb_package(archive_path)
            except (OSError, ValueError, subprocess.SubprocessError, TimeoutError) as error:
                raise SystemExit(f"could not safely inspect upstream .deb package: {error}") from error
            if (deb_evidence["control"].get("architecture") or "").lower() not in {"amd64", "x86_64", "all"}:
                raise SystemExit("upstream .deb is not an x86_64 payload")
        elif re.search(r"\.(?:tar\.(?:gz|xz|zst|bz2)|tgz)$", asset_name):
            try:
                tar_evidence = inspect_tar_archive(archive_path)
            except (OSError, ValueError, subprocess.SubprocessError, TimeoutError) as error:
                raise SystemExit(f"could not safely inspect upstream archive: {error}") from error
        if (archive_evidence or deb_evidence or tar_evidence):
            elf_evidence = inspect_payload_elves(
                archive_path, int(asset["size"]), deb_evidence=deb_evidence
            )
    checksum_asset = None
    for candidate in CHECKSUM_MANIFESTS:
        manifest_asset = next((item for item in release.get("assets", []) if item.get("name") == candidate), None)
        if not manifest_asset:
            continue
        try:
            manifest = get_excerpt(manifest_asset["browser_download_url"], 128 * 1024)
        except (urllib.error.URLError, TimeoutError):
            continue
        status = checksum_manifest_status(manifest, asset_name, checksum)
        if status == "mismatch":
            # The one real integrity alarm available: fail, write nothing,
            # and never print "verified" over a mismatching manifest.
            raise SystemExit(
                f"checksum manifest {candidate} lists a different SHA-256 for "
                f"{asset_name}; refusing to package a mismatching download")
        if status == "matched":
            checksum_asset = candidate
            break
    try:
        readme = get_excerpt(f"https://raw.githubusercontent.com/{repo}/{urllib.parse.quote(tag, safe='')}/README.md", 5000)
    except (urllib.error.URLError, TimeoutError):
        readme = ""
    destination.mkdir(parents=True, exist_ok=aur_reference)
    archive_suffix = ""
    if tar_evidence:
        archive_suffix = next((suffix for suffix in (".tar.xz", ".tar.gz", ".tar.zst", ".tar.bz2", ".tgz")
                               if asset_name.endswith(suffix)), ".tar.xz")
    source_name = (f"{pkgbase}.pkg.tar.zst" if archive_evidence
                   else f"{pkgbase}.deb" if deb_evidence
                   else f"{pkgbase}{archive_suffix}" if tar_evidence
                   else asset_name)
    source = f"{source_name}::{asset['browser_download_url']}"
    metadata = [f'pkgbase = {json.dumps(pkgbase)}', 'source = "custom"', 'acquisition = "upstream-binary"',
                'build_method = "upstream_binary"', 'source_origin = "github_release"']
    # Tracking needs a checksum source for future releases: an upstream
    # manifest when one matched, otherwise the digest GitHub records for
    # the asset (cross-checked against the downloaded bytes here).
    api_digest = (asset.get("digest") or "").removeprefix("sha256:")
    if not checksum_asset and api_digest and api_digest != checksum:
        raise SystemExit(
            f"GitHub asset digest for {asset_name} does not match the "
            "downloaded bytes; refusing to package a mismatching download")
    if checksum_asset or api_digest:
        asset_pattern, source_pattern = template_tracking_patterns(
            asset_name, asset["browser_download_url"], tag, version)
        if asset_pattern and source_pattern and tag.startswith("v"):
            metadata.extend([
                f'github_repo = {json.dumps(repo)}',
                f'release_version_format = {json.dumps(version_format)}',
                f'release_asset = {json.dumps(asset_pattern)}',
            ])
            if checksum_asset:
                metadata.append(f'checksum_asset = {json.dumps(checksum_asset)}')
            metadata.append(
                f'srcinfo_source = {json.dumps(source_name + "::" + source_pattern)}')
    (destination / "package.toml").write_text("\n".join(metadata) + "\n", encoding="utf-8")
    repo_description = repo_license = ""
    try:
        repo_meta = get_json(f"https://api.github.com/repos/{repo}")
        repo_description = repo_meta.get("description") or ""
        repo_license = ((repo_meta.get("license") or {}).get("spdx_id") or "")
        if repo_license == "NOASSERTION":
            repo_license = ""
    except (urllib.error.URLError, TimeoutError, ValueError):
        pass
    launcher = launcher_for(archive_evidence, deb_evidence, elf_evidence, pkgbase)
    if not aur_reference:
        if archive_evidence:
            recipe = render_arch_package_recipe(pkgbase, version, repo, source_name, source, checksum,
                                                archive_evidence, launcher=launcher,
                                                fallback_description=repo_description, fallback_license=repo_license)
        elif deb_evidence:
            recipe = render_deb_recipe(pkgbase, version, repo, source_name, source, checksum,
                                       deb_evidence, launcher=launcher,
                                       fallback_description=repo_description, fallback_license=repo_license)
        elif tar_evidence:
            recipe = load_script_module("archive_layout", "archive_layout.py").render_archive_recipe(
                pkgbase, tag_pkgver, repo, source_name, source, checksum, tar_evidence, elf_evidence,
                pkgrel=tag_pkgrel)
        else:
            recipe = render_generic_recipe(pkgbase, version, repo, asset_name, source, checksum,
                                       fallback_description=repo_description, fallback_license=repo_license)
        (destination / "PKGBUILD").write_text(recipe[0], encoding="utf-8")
        (destination / ".SRCINFO").write_text(recipe[1], encoding="utf-8")
    ranking = None
    try:
        ranked = load_script_module("select_artifact", "select-artifact.py").rank_assets(releases)
        selected = ranked.get("selected") or {}
        ranking = {
            "requested": asset_name,
            "selected": selected.get("name"),
            "tier": selected.get("tier"),
            "reason": selected.get("reason"),
            "note": artifact_ranking_note(ranked, asset_name),
        }
    except (OSError, ValueError, ImportError, TypeError, subprocess.SubprocessError) as error:
        ranking = {"available": False, "reason": f"artifact ranking unavailable: {error}"}
    evidence = {
        "repository": repo, "release_tag": tag, "asset_name": asset_name,
        "asset_url": asset["browser_download_url"],
        "asset_size": int(asset["size"]), "asset_sha256": checksum,
        "untrusted_text": {
            "release_name": wrap_untrusted("release_name", release.get("name", ""), 500),
            "release_notes": wrap_untrusted("release_notes", release.get("body", ""), 5000),
            "readme_excerpt": wrap_untrusted("readme_excerpt", readme, 5000),
            "request_purpose": wrap_untrusted("request_purpose", request["purpose"], 2000),
            "request_notes": wrap_untrusted("request_notes", request["notes"], 2000),
        },
        "release_checksum_manifest": checksum_asset or "GitHub asset digest",
        "aur_recipe_reference_imported": aur_reference,
        "arch_package_evidence": archive_evidence,
        "deb_package_evidence": deb_evidence,
        "elf_evidence": elf_evidence,
        "artifact_ranking": ranking,
        "launcher": launcher,
        "tar_package_evidence": tar_evidence,
    }
    while len(json.dumps(evidence, ensure_ascii=False)) > 15000:
        for key in ("readme_excerpt", "release_notes", "request_notes", "request_purpose"):
            wrapped = evidence["untrusted_text"].get(key, "")
            # Shrink the payload inside the delimiters, never the delimiters.
            body = wrapped.split("\n", 1)[1].rsplit("\n", 1)[0] if "\n" in wrapped else ""
            if len(body) > 1000:
                evidence["untrusted_text"][key] = wrap_untrusted(key, body[:-1000], 6000)
                break
        else:
            raise SystemExit("upstream evidence cannot fit the router input limit")
    evidence_path = Path(os.environ.get("INTAKE_EVIDENCE_PATH", "/tmp/package-intake-evidence.json"))
    evidence_path.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
    if checksum_asset:
        print(f"Prepared {pkgbase} from {repo} release {tag}; "
              f"asset SHA-256 verified against {checksum_asset}.")
    else:
        print(f"Prepared {pkgbase} from {repo} release {tag}; "
              "asset SHA-256 recorded (no matching upstream checksum manifest).")


if __name__ == "__main__":
    main()
