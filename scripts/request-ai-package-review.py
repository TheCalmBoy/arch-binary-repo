"""Ask the AI router for a bounded review of one package recipe snapshot.

Deterministic gates decide first (naming/provenance derived from the
recipe, effective source URL/checksum preservation, and the
validate-ai-patch diff classifier on any proposed patch); this LLM
review is a fallback diagnosis only, with the evidence bundle (file
manifest incl. truncation, build log, validation output, catalog state,
naming rule) and untrusted-data isolation. No human review ever.

Fail-closed contract: a deferred review (missing credentials, router
down, invalid reply, rejected patch) exits 2 and a review with high
findings exits 3; neither is a green "reviewed" result a caller may
auto-merge past.  Oversized recipes are truncated with an explicit
manifest, never deferred into evading review, and the AI may not edit a
file it only saw truncated.
Naming rule: the -bin suffix is only for upstream-binary repacks; source builds use the plain name without -bin.
"""

import hashlib
import html
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_metadata  # noqa: E402
import rationale as why  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SAFE_NAMES = {"PKGBUILD", ".SRCINFO", "package.toml", "README.md", "install.sh"}
MAX_FILES = 12
MAX_FILE_CHARS = 16_000
MAX_TOTAL_CHARS = 48_000
MAX_RESPONSE_BYTES = 256 * 1024
MAX_PAYLOAD_BYTES = 96 * 1024
# The router rejects evidence_bundle JSON over 24_000 chars and the file
# manifest lives inside it: cap the manifest itself (with an explicit
# omitted-entries summary) so many safe files cannot 400 every review.
MAX_MANIFEST_ENTRIES = 48
MAX_EVIDENCE_BUNDLE_CHARS = 24_000
CORE_FILES = ("PKGBUILD", ".SRCINFO", "package.toml")
CHECKSUM_FIELD = re.compile(
    r"^(md5|sha1|sha224|sha256|sha384|sha512|b2)sums(_[a-z0-9_]+)?$")
SOURCE_FIELD = re.compile(r"^source(_[a-z0-9_]+)?$")

NAMING_RULE = ("Naming rule: the -bin suffix is only for upstream-binary repacks; "
               "source builds use the plain name without -bin.")


def _package_folder(pkgbase):
    folder = ROOT / "packages" / pkgbase
    if folder.is_symlink():
        raise SystemExit(f"package folder is a symlink: {pkgbase}")
    return folder


def check_naming(pkgbase):
    """Naming rule: the -bin suffix is only for upstream-binary repacks; source builds use the plain name without -bin.

    The build method is derived from the recipe and cross-checked
    against package.toml; the declaration alone never decides naming.
    """
    folder = _package_folder(pkgbase)
    try:
        import tomllib
        metadata = tomllib.loads(
            (folder / "package.toml").read_text(encoding="utf-8"))
        recipe = (folder / "PKGBUILD").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SystemExit(f"cannot read package metadata: {error}")
    except Exception as error:
        raise SystemExit(f"package metadata is not valid TOML: {error}")
    try:
        build_method, _origin = package_metadata.resolve_provenance(metadata, recipe)
        package_metadata.enforce_naming(build_method, pkgbase)
    except (ValueError, TypeError) as error:
        raise SystemExit(f"package naming does not match its build method: {error}. {NAMING_RULE}")
    # enforce_naming is one-directional; the canonical rule is both ways.
    if build_method == "source_build" and pkgbase.endswith("-bin"):
        raise SystemExit(f"package naming does not match its build method: {pkgbase} is a "
                         f"source build. {NAMING_RULE}")
    metadata = dict(metadata)
    metadata["build_method"] = build_method
    return metadata


def safe_name(name):
    return name in SAFE_NAMES or name.endswith(
        (".install", ".patch", ".service", ".desktop", ".conf"))


def _truncate(content, limit, path):
    """Truncate to ``limit`` chars with an explicit, counted marker."""
    if len(content) <= limit:
        return content, False
    marker = (f"\n[truncated for review: {path} is {len(content)} chars, "
              f"sha256={hashlib.sha256(content.encode()).hexdigest()}]\n")
    keep = max(limit - len(marker), 0)
    return content[:keep] + marker, True


def package_files(pkgbase):
    """Bounded recipe files plus a manifest; oversize truncates, never evades.

    Returns ``(files, manifest)`` where manifest records every safe file
    seen (included, truncated or omitted) with size and sha256, so a
    recipe padded past the limits still gets reviewed and the omission
    is evidence, not silence.
    """
    folder = _package_folder(pkgbase)
    if not folder.is_dir():
        raise ValueError(f"package folder does not exist: {pkgbase}")
    candidates = []
    for path in sorted(folder.rglob("*")):
        relative = path.relative_to(folder)
        if path.is_symlink():
            raise ValueError(f"refusing symlink: {relative}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f"refusing non-regular file: {relative}")
        if safe_name(path.name):
            candidates.append((relative.as_posix(), path))
    if not any(name == "PKGBUILD" for name, _ in candidates):
        raise ValueError("package is missing PKGBUILD")
    # Core files first, then the rest by path; the cap omits, it does not defer.
    candidates.sort(key=lambda item: (
        CORE_FILES.index(item[0]) if item[0] in CORE_FILES else len(CORE_FILES),
        item[0]))
    files, manifest, total = [], [], 0
    for name, path in candidates:
        content = path.read_text(encoding="utf-8")
        entry = {"path": f"packages/{pkgbase}/{name}",
                 "chars": len(content),
                 "sha256": hashlib.sha256(content.encode()).hexdigest(),
                 "included": False, "truncated": False}
        manifest.append(entry)
        if len(files) >= MAX_FILES:
            continue
        budget = min(MAX_FILE_CHARS, MAX_TOTAL_CHARS - total)
        if budget <= 0:
            continue
        shown, truncated = _truncate(content, budget, name)
        total += len(shown)
        entry["included"] = True
        entry["truncated"] = truncated
        files.append({"path": entry["path"], "content": shown})
    if not files:
        raise ValueError("package files exceed review limits")
    if len(manifest) > MAX_MANIFEST_ENTRIES:
        omitted_entries = len(manifest) - MAX_MANIFEST_ENTRIES
        manifest = manifest[:MAX_MANIFEST_ENTRIES] + [{
            "path": f"packages/{pkgbase}/[manifest truncated]",
            "chars": 0, "sha256": "", "included": False, "truncated": False,
            "omitted_manifest_entries": omitted_entries,
        }]
    return files, manifest


def previous_rationale(pkgbase, limit=4000):
    """The reasoning this package carried last time, so a repeat is visible."""
    path = _package_folder(pkgbase) / "RATIONALE.md"
    if not path.is_file() or path.is_symlink():
        return ""
    try:
        return path.read_text(encoding="utf-8")[:limit]
    except (OSError, UnicodeError):
        return ""


def markdown_text(value):
    text = html.escape(str(value))
    for char in ("|", "[", "]", "(", ")", "!", "@", "`"):
        text = text.replace(char, f"&#{ord(char)};")
    return text.replace("\n", " ").replace("\r", " ")


def record_review_reasoning(pkgbase, result):
    """Store why the review raised or dropped its findings, best effort."""
    try:
        recorded = why.validate(result.get("rationale"), require=False,
                                require_items=bool(result.get("findings")))
        if recorded is None:
            return
        path = _package_folder(pkgbase) / why.RATIONALE_NAME
        if path.is_symlink():
            return
        existing = path.read_text(encoding="utf-8") if path.is_file() else ""
        path.write_text(why.merge(existing, why.render_section("AI review", recorded)),
                        encoding="utf-8")
    except (OSError, UnicodeError, why.RationaleError):
        return


def write_report(path, status, summary, findings=(), details=""):
    lines = ["## AI recipe review", "", f"**Status:** {status}", "", markdown_text(summary)]
    if findings:
        lines += ["", "| Severity | File and line | Finding | Suggested action | Confidence |",
                  "|---|---|---|---|---:|"]
        for item in findings:
            location = item["path"] + (f":{item['line']}" if item["line"] is not None else "")
            lines.append("| " + " | ".join((markdown_text(item["severity"]),
                markdown_text(location), markdown_text(item["issue"]),
                markdown_text(item["recommendation"]),
                f"{item['confidence']:.0%}")) + " |")
    if details:
        lines += ["", markdown_text(details)]
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temporary.replace(target)


def _pkgbuild_source_facts(content):
    """Effective source/checksum facts of one PKGBUILD, or None if unknown.

    Compares expanded final values of every source*/<algo>sums* field
    (arch variants and ``+=`` included) plus every assignment, in order,
    to the variables those fields transitively reference -- so bumping
    pkgver, editing ``_sum``, or hiding a change in a masked conditional
    branch all change the facts.  Unexpandable recipes return None and
    the caller fails closed.
    """
    assignments, env = package_metadata.parse_assignments(content)
    fields = sorted({item["name"] for item in assignments
                     if SOURCE_FIELD.match(item["name"])
                     or CHECKSUM_FIELD.match(item["name"])})
    if not fields:
        return None
    relevant = set(fields)
    frontier = set(fields)
    by_name = {}
    for item in assignments:
        by_name.setdefault(item["name"], []).append(item)
    while frontier:
        name = frontier.pop()
        for item in by_name.get(name, []):
            for reference in item["references"]:
                if reference not in relevant:
                    relevant.add(reference)
                    frontier.add(reference)
    history = []
    for item in assignments:
        if item["name"] not in relevant:
            continue
        if item["values"] is None:
            return None
        history.append((item["name"], item["append"], tuple(item["values"])))
    final = {}
    for field in fields:
        value = env.get(field)
        if value is None:
            return None
        final[field] = tuple(value) if isinstance(value, list) else (value,)
    return {"fields": final, "history": tuple(history)}


def _srcinfo_source_facts(content):
    facts = {}
    for line in content.splitlines():
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if separator and (SOURCE_FIELD.match(key) or CHECKSUM_FIELD.match(key)):
            facts.setdefault(key, []).append(value)
    return {key: tuple(values) for key, values in facts.items()} or None


def source_facts(files, changes, truncated_paths=()):
    """True only if a proposed patch provably preserves sources/checksums.

    Changes may only touch files that were supplied in full: no new
    files, no duplicates, no edits to truncated/omitted files, and the
    effective (expanded) source and checksum facts of PKGBUILD and
    .SRCINFO must be identical before and after.
    """
    if not isinstance(changes, list) or len(changes) > 8:
        return False
    if any(not isinstance(item, dict)
           or not isinstance(item.get("path"), str)
           or not isinstance(item.get("content"), str)
           or len(item["content"]) > MAX_FILE_CHARS
           for item in changes):
        return False
    original = {item["path"]: item["content"] for item in files}
    if len(original) != len(files):
        return False
    proposed = dict(original)
    seen = set()
    for item in changes:
        if item["path"] in seen or item["path"] not in original \
                or item["path"] in set(truncated_paths):
            return False
        seen.add(item["path"])
        proposed[item["path"]] = item["content"]
    for filename, facts_of in (("PKGBUILD", _pkgbuild_source_facts),
                               (".SRCINFO", _srcinfo_source_facts)):
        suffix = "/" + filename
        before = next((content for path, content in original.items()
                       if path.endswith(suffix)), None)
        after = next((content for path, content in proposed.items()
                      if path.endswith(suffix)), None)
        if before is None or after is None:
            return False
        before_facts, after_facts = facts_of(before), facts_of(after)
        if before_facts is None or after_facts is None \
                or before_facts != after_facts:
            return False
    return True


def valid_findings(findings, files):
    paths = {item["path"]: item["content"] for item in files}
    if not isinstance(findings, list) or len(findings) > 12:
        return False
    for item in findings:
        if not isinstance(item, dict) \
                or item.get("severity") not in {"high", "medium", "low", "info"} \
                or item.get("path") not in paths:
            return False
        line = item.get("line")
        if line is not None and (isinstance(line, bool)
                                 or not isinstance(line, int) or line < 1
                                 or line > paths[item["path"]].count("\n") + 1):
            return False
        confidence = item.get("confidence")
        if isinstance(confidence, bool) \
                or not isinstance(confidence, (int, float)) \
                or not 0 <= confidence <= 1:
            return False
        for field in ("issue", "recommendation"):
            value = item.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > 600:
                return False
    return True


def _router_url(raw):
    url = (raw or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    loopback = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if not url or parsed.query or parsed.fragment or parsed.username \
            or not parsed.hostname \
            or not (parsed.scheme == "https"
                    or (parsed.scheme == "http" and loopback)):
        return None
    return url


def _manifest_summary(manifest):
    for entry in manifest:
        if "omitted_manifest_entries" in entry:
            return entry
    return None


def shrink_payload(payload, manifest, truncated_paths):
    """Shrink payload to the router caps; True if it fits, False to defer.

    Guaranteed termination: every iteration strictly reduces the payload
    (a manifest entry is dropped into the summary count, a file/log/
    rationale is at least halved or emptied), and every reducible field
    has a floor at empty, so the loop cannot spin on idempotent cuts
    like ``excerpt[-1000:]`` when the excerpt is already <=1000 chars
    and an unbounded manifest is what busts the cap.
    """
    def encoded_size():
        return len(json.dumps(payload).encode())

    def bundle_size():
        return len(json.dumps(payload.get("evidence_bundle", {})))

    while encoded_size() > MAX_PAYLOAD_BYTES or \
            bundle_size() > MAX_EVIDENCE_BUNDLE_CHARS:
        # Manifest first when the bundle cap is the binding constraint:
        # it is the only unbounded part (one entry per safe file).
        real_entries = [entry for entry in manifest
                        if "omitted_manifest_entries" not in entry]
        if bundle_size() > MAX_EVIDENCE_BUNDLE_CHARS and len(real_entries) > 1:
            summary = _manifest_summary(manifest)
            if summary is None:
                summary = {"path": "[manifest truncated]", "chars": 0,
                           "sha256": "", "included": False, "truncated": False,
                           "omitted_manifest_entries": 0}
                manifest.append(summary)
            dropped = real_entries[-1]
            manifest.remove(dropped)
            summary["omitted_manifest_entries"] += 1
            continue
        largest = max(payload["files"], key=lambda item: len(item["content"]),
                      default=None)
        if largest is not None and len(largest["content"]) > 1000:
            shown, _ = _truncate(largest["content"],
                                 len(largest["content"]) // 2,
                                 largest["path"])
            largest["content"] = shown
            truncated_paths.add(largest["path"])
            for entry in manifest:
                if entry["path"] == largest["path"]:
                    entry["truncated"] = True
            continue
        if payload.get("build_log_excerpt"):
            excerpt = payload["build_log_excerpt"]
            payload["build_log_excerpt"] = excerpt[-1000:] \
                if len(excerpt) > 1000 else ""
            continue
        if payload.get("previous_rationale"):
            rationale = payload["previous_rationale"]
            payload["previous_rationale"] = rationale[:1000] \
                if len(rationale) > 1000 else ""
            continue
        if largest is not None and largest["content"]:
            # <=1000 chars: halve outright (a truncation marker would not
            # shrink it), still strictly smaller every iteration.
            largest["content"] = largest["content"][:len(largest["content"]) // 2]
            truncated_paths.add(largest["path"])
            for entry in manifest:
                if entry["path"] == largest["path"]:
                    entry["truncated"] = True
            continue
        if len(real_entries) > 1:
            summary = _manifest_summary(manifest)
            if summary is None:
                summary = {"path": "[manifest truncated]", "chars": 0,
                           "sha256": "", "included": False, "truncated": False,
                           "omitted_manifest_entries": 0}
                manifest.append(summary)
            manifest.remove(real_entries[-1])
            summary["omitted_manifest_entries"] += 1
            continue
        return False
    return True


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2:
        print("usage: request-ai-package-review.py PKGBASE REPORT.md",
              file=sys.stderr)
        return 2
    pkgbase, report_path = argv
    if not package_metadata.NAME.fullmatch(pkgbase) or len(pkgbase) > 64:
        print("invalid package base", file=sys.stderr)
        return 2
    metadata = check_naming(pkgbase)
    try:
        files, manifest = package_files(pkgbase)
    except (OSError, UnicodeError, ValueError) as error:
        write_report(report_path, "deferred",
                     "The recipe could not be prepared for bounded review.",
                     details=str(error))
        return 2
    truncated_paths = {entry["path"] for entry in manifest if entry["truncated"]}
    omitted = [entry["path"] for entry in manifest
               if not entry["included"] and "omitted_manifest_entries" not in entry]
    omitted_count = len(omitted) + sum(
        entry.get("omitted_manifest_entries", 0) for entry in manifest)

    auth = os.environ.get("AI_ROUTER_AUTH", "").strip()
    base_url = _router_url(os.environ.get("AI_ROUTER_URL", ""))
    if not auth or any(c.isspace() for c in auth) or base_url is None:
        write_report(report_path, "deferred",
                     "AI router credentials or URL are not configured "
                     "(https URL required, loopback http exempt).")
        return 2
    run_id = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("GITHUB_RUN_ID", "local")) or "local"
    attempt = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("GITHUB_RUN_ATTEMPT", "1")) or "1"
    issue = os.environ.get("ISSUE_NUMBER", "")
    suffix = f"issue-{issue}" if issue.isdigit() else f"aur-{pkgbase}"
    payload = {
        "request_id": f"{suffix}-review-{run_id}-{attempt}-{pkgbase}",
        "pkgbase": pkgbase,
        "reason": "package_review",
        "session_key": suffix,
        "files": files,
        "upstream_evidence": "",
        # Prior model rationale is untrusted data; the router delimits it.
        "previous_rationale": previous_rationale(pkgbase),
        "build_log_excerpt": os.environ.get("BUILD_LOG_EXCERPT", "")[-8000:],
        "evidence_bundle": {
            "deterministic_gate": {
                "decision": "llm_fallback_review",
                "reasons": ["AUR recipe snapshot needs diagnosis beyond deterministic checks"],
                "note": ("Deterministic naming/source gates ran first; any proposed patch "
                         "must pass effective source URL/checksum preservation and the "
                         "validate-ai-patch diff classifier (no .install/install=/"
                         "replaces/provides/conflicts/backup changes, no extra sources, "
                         "no curl/wget pipe-to-shell or network fetch in build/package, "
                         "no setuid chmod) or it is rejected autonomously; no human review. "
                         "Files marked truncated/omitted in file_manifest were not seen "
                         "in full and must not be edited."),
            },
            "naming_rule": NAMING_RULE,
            "catalog_state": {
                "build_method": metadata.get("build_method"),
                "source_origin": metadata.get("source_origin"),
                "acquisition": metadata.get("acquisition"),
            },
            "file_manifest": manifest,
            "diff": "AUR snapshot as imported; no prior catalog entry diff is available to this script",
            "validation_output": [
                "naming/provenance gate passed: " + NAMING_RULE,
                "effective source URL/checksum preservation will be enforced deterministically on any patch",
            ],
            # Files, previous rationale and build log are fenced as
            # untrusted by the router itself; nothing extra is trusted here.
            "untrusted_text": {},
        },
    }
    # Shrink deterministically instead of deferring: an oversized recipe
    # must not evade review by exceeding the router request cap, and the
    # shrink must always terminate (see shrink_payload).
    if not shrink_payload(payload, manifest, truncated_paths):
        write_report(report_path, "deferred",
                     "The package evidence exceeds the router request limit.")
        return 2
    encoded_payload = json.dumps(payload).encode()
    request = urllib.request.Request(
        base_url + "/v1/repair", data=encoded_payload,
        headers={"Authorization": f"Bearer {auth}",
                 "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("router response exceeds size limit")
        result = json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        reason = getattr(error, "code", None) or type(error).__name__
        write_report(report_path, "deferred",
                     "AI review was unavailable; the recipe is NOT cleared "
                     "by this gate and must not auto-merge on its strength.",
                     details=f"Router result: {reason}.")
        return 2

    summary = result.get("summary") if isinstance(result, dict) else None
    if not isinstance(result, dict) or result.get("status") != "ok" \
            or not valid_findings(result.get("findings"), files) \
            or not isinstance(summary, str) or len(summary) > 2000:
        write_report(report_path, "deferred",
                     "The router did not return a valid review; no AI changes were applied.")
        return 2
    findings = result["findings"]
    if any(item["severity"] == "high" for item in findings):
        record_review_reasoning(pkgbase, result)
        write_report(report_path, "blocked: high-severity findings",
                     summary or "Review completed.", findings)
        return 3
    if not isinstance(result.get("changes"), list) \
            or not source_facts(files, result["changes"], truncated_paths):
        write_report(report_path, "deferred",
                     "The AI suggestion changed effective source URLs or "
                     "checksums (or edited a file not supplied in full); "
                     "no AI changes were applied.", findings)
        return 2
    response_path = Path(report_path).with_suffix(".json")
    try:
        response_path.parent.mkdir(parents=True, exist_ok=True)
        response_path.write_text(json.dumps(result), encoding="utf-8")
        if result.get("changes"):
            subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "validate-ai-patch.py"),
                 pkgbase, str(response_path), "--review"],
                cwd=ROOT, check=True, capture_output=True, text=True, timeout=60)
    except subprocess.CalledProcessError as error:
        write_report(report_path, "deferred",
                     "The AI suggested a change that failed local validation; "
                     "no review edits were applied.",
                     findings, details=(error.stderr or "").strip()[:500])
        return 2
    except (OSError, subprocess.TimeoutExpired) as error:
        write_report(report_path, "deferred",
                     "Local patch validation could not run; no review edits "
                     "were applied.", findings, details=str(error)[:500])
        return 2
    finally:
        response_path.unlink(missing_ok=True)
    status = ("reviewed; suggested edits passed the deterministic diff "
              "classifier and were applied" if result.get("changes")
              else "reviewed; no recipe edits suggested")
    if omitted or truncated_paths:
        status += (f" (partial file visibility: {len(truncated_paths)} "
                   f"truncated, {omitted_count} omitted; see manifest)")
    if not result.get("changes"):
        # With changes, validate-ai-patch already recorded the rationale.
        record_review_reasoning(pkgbase, result)
    if not findings:
        summary = f"No actionable findings. {summary}"
    write_report(report_path, status, summary, findings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
