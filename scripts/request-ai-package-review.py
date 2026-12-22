"""Ask the AI router for a bounded review of one package recipe snapshot.

Deterministic gates decide first (naming, source URL/checksum preservation,
and the validate-ai-patch diff classifier on any proposed patch); this LLM
review is a fallback diagnosis only, with the full evidence bundle (diff,
build logs, validation output, catalog/.SRCINFO state, naming rule) and
untrusted-data isolation. No human review ever.
Naming rule: the -bin suffix is only for upstream-binary repacks; source builds use the plain name without -bin.
"""

import html
import json
import os
import re
import subprocess
import sys
import urllib.error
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


NAMING_RULE = ("Naming rule: the -bin suffix is only for upstream-binary repacks; "
               "source builds use the plain name without -bin.")


def check_naming(pkgbase):
    """Naming rule: the -bin suffix is only for upstream-binary repacks; source builds use the plain name without -bin."""
    metadata_path = ROOT / "packages" / pkgbase / "package.toml"
    try:
        import tomllib
        metadata = tomllib.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        raise SystemExit(f"cannot read package metadata: {error}")
    except Exception as error:
        raise SystemExit(f"package metadata is not valid TOML: {error}")
    try:
        package_metadata.enforce_naming(metadata.get("build_method"), pkgbase)
    except (ValueError, TypeError) as error:
        raise SystemExit(f"package naming does not match its build method: {error}. {NAMING_RULE}")
    # enforce_naming is one-directional; the canonical rule is both ways.
    if metadata.get("build_method") == "source_build" and pkgbase.endswith("-bin"):
        raise SystemExit(f"package naming does not match its build method: {pkgbase} is a "
                         f"source build. {NAMING_RULE}")
    return metadata


def package_files(pkgbase):
    folder = ROOT / "packages" / pkgbase
    files = []
    total = 0
    for path in sorted(folder.iterdir()):
        if not path.is_file() or not safe_name(path.name):
            continue
        if path.is_symlink():
            raise ValueError(f"refusing symlink: {path.name}")
        content = path.read_text(encoding="utf-8")
        if len(content) > MAX_FILE_CHARS:
            raise ValueError(f"file exceeds review limit: {path.name}")
        total += len(content)
        files.append({"path": f"packages/{pkgbase}/{path.name}", "content": content})
    if not files or len(files) > MAX_FILES or total > MAX_TOTAL_CHARS:
        raise ValueError("package files exceed review limits")
    if not any(item["path"].endswith("/PKGBUILD") for item in files):
        raise ValueError("package is missing PKGBUILD")
    return files


def previous_rationale(pkgbase, limit=4000):
    """The reasoning this package carried last time, so a repeat is visible."""
    path = ROOT / "packages" / pkgbase / "RATIONALE.md"
    if not path.is_file() or path.is_symlink():
        return ""
    return path.read_text(encoding="utf-8")[:limit]


def safe_name(name):
    return name in SAFE_NAMES or name.endswith((".install", ".patch", ".service", ".desktop", ".conf"))


def markdown_text(value):
    return html.escape(str(value)).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def record_review_reasoning(pkgbase, result):
    """Store why the review raised or dropped its findings, best effort."""
    try:
        recorded = why.validate(result.get("rationale"), require=False,
                                require_items=bool(result.get("findings")))
        if recorded is None:
            return
        path = ROOT / "packages" / pkgbase / why.RATIONALE_NAME
        if path.is_symlink():
            return
        existing = path.read_text(encoding="utf-8") if path.is_file() else ""
        path.write_text(why.merge(existing, why.render_section("AI review", recorded)), encoding="utf-8")
    except (OSError, why.RationaleError):
        return


def write_report(path, status, summary, findings=(), details=""):
    lines = ["## AI recipe review", "", f"**Status:** {status}", "", markdown_text(summary)]
    if findings:
        lines += ["", "| Severity | File and line | Finding | Suggested action | Confidence |", "|---|---|---|---|---:|"]
        for item in findings:
            location = item["path"] + (f":{item['line']}" if item["line"] is not None else "")
            lines.append("| " + " | ".join((markdown_text(item["severity"]), markdown_text(location),
                markdown_text(item["issue"]), markdown_text(item["recommendation"]),
                f"{item['confidence']:.0%}")) + " |")
    if details:
        lines += ["", markdown_text(details)]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def source_facts(files, changes):
    if not isinstance(changes, list) or len(changes) > 8:
        return False
    if any(not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("content"), str)
           for item in changes):
        return False
    proposed = {item["path"]: item["content"] for item in files}
    proposed.update({item["path"]: item["content"] for item in changes})
    for filename in ("PKGBUILD", ".SRCINFO"):
        suffix = "/" + filename
        original = next((item["content"] for item in files if item["path"].endswith(suffix)), "")
        updated = next((content for path, content in proposed.items() if path.endswith(suffix)), "")
        def urls(content):
            return set(re.findall(r"https?://[^\s\"'<>]+", content))
        def checksums(content):
            names = r"md5sums|sha1sums|sha224sums|sha256sums|sha384sums|sha512sums|b2sums"
            arrays = tuple(re.sub(r"\s+", "", block) for block in re.findall(
                rf"(?ims)^\s*(?:{names})\s*=\s*\([^)]*\)", content))
            entries = tuple(re.sub(r"\s+", "", line) for line in re.findall(
                rf"(?im)^\s*(?:{names})\s*=\s*[^\n]+", content))
            return arrays, entries
        if urls(original) != urls(updated) or checksums(original) != checksums(updated):
            return False
    return True


def valid_findings(findings, files):
    paths = {item["path"] for item in files}
    if len(findings) > 12:
        return False
    for item in findings:
        if (not isinstance(item, dict) or item.get("severity") not in {"high", "medium", "low", "info"}
                or item.get("path") not in paths
                or not (item.get("line") is None or isinstance(item.get("line"), int) and item["line"] > 0)
                or not isinstance(item.get("issue"), str) or not item["issue"].strip() or len(item["issue"]) > 600
                or not isinstance(item.get("recommendation"), str) or not item["recommendation"].strip() or len(item["recommendation"]) > 600
                or not isinstance(item.get("confidence"), (int, float)) or not 0 <= item["confidence"] <= 1):
            return False
    return True


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: request-ai-package-review.py PKGBASE REPORT.md")
    pkgbase, report_path = sys.argv[1:]
    if not re.fullmatch(r"[A-Za-z0-9@._+-]{1,64}", pkgbase):
        raise SystemExit("invalid package base")
    metadata = check_naming(pkgbase)
    try:
        files = package_files(pkgbase)
    except (OSError, UnicodeError, ValueError) as error:
        write_report(report_path, "deferred", "The recipe could not be prepared for bounded review.", details=str(error))
        return

    auth = os.environ.get("AI_ROUTER_AUTH", "")
    base_url = os.environ.get("AI_ROUTER_URL", "").rstrip("/")
    if not auth or not base_url:
        write_report(report_path, "deferred", "AI router credentials or URL are not configured.")
        return
    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    issue = os.environ.get("ISSUE_NUMBER")
    suffix = f"issue-{issue}" if issue else f"aur-{pkgbase}"
    by_name = {item["path"].rsplit("/", 1)[-1]: item["content"] for item in files}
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
                         "must pass source URL/checksum preservation and the "
                         "validate-ai-patch diff classifier (no .install/install=/"
                         "replaces/provides/conflicts/backup changes, no extra sources, "
                         "no curl/wget pipe-to-shell or network fetch in build/package, "
                         "no setuid chmod) or it is rejected autonomously; no human review."),
            },
            "naming_rule": NAMING_RULE,
            "catalog_state": {
                "build_method": metadata.get("build_method"),
                "source_origin": metadata.get("source_origin"),
                "package_toml": by_name.get("package.toml", ""),
                "srcinfo": by_name.get(".SRCINFO", ""),
            },
            "diff": "AUR snapshot as imported; package files are the candidate diff against no prior catalog entry",
            "validation_output": [
                "naming gate passed: " + NAMING_RULE,
                "source URL/checksum preservation will be enforced deterministically on any patch",
            ],
            "untrusted_text": {},
        },
    }
    encoded_payload = json.dumps(payload).encode()
    if len(encoded_payload) > 96 * 1024:
        write_report(report_path, "deferred", "The selected package files exceed the router's request-size limit.")
        return
    request = urllib.request.Request(
        base_url + "/v1/repair", data=encoded_payload,
        headers={"Authorization": f"Bearer {auth}", "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            result = json.load(response)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        reason = getattr(error, "code", None) or type(error).__name__
        write_report(report_path, "deferred", "AI review was unavailable; deterministic gates decide and the imported recipe is used unchanged.", details=f"Router result: {reason}.")
        return

    if (not isinstance(result, dict) or result.get("status") != "ok"
            or not isinstance(result.get("findings"), list) or not valid_findings(result["findings"], files)):
        write_report(report_path, "deferred", "The router did not return a valid review; no AI changes were applied.")
        return
    if not isinstance(result.get("changes"), list) or not source_facts(files, result["changes"]):
        write_report(report_path, "deferred", "The AI suggestion changed source URLs or checksums; no AI changes were applied.")
        return
    response_path = Path(report_path).with_suffix(".json")
    response_path.write_text(json.dumps(result), encoding="utf-8")
    if result.get("changes"):
        try:
            subprocess.run([sys.executable, str(ROOT / "scripts" / "validate-ai-patch.py"), pkgbase,
                            str(response_path), "--review"], cwd=ROOT, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as error:
            write_report(report_path, "deferred", "The AI suggested a change that failed local validation; no review edits were applied.", details=error.stderr.strip()[:500])
            return
    findings = result["findings"]
    status = "reviewed; suggested edits passed the deterministic diff classifier and were applied" if result.get("changes") else "reviewed; no recipe edits suggested"
    record_review_reasoning(pkgbase, result)
    summary = result.get("summary") or "Review completed."
    if not findings:
        summary = f"No actionable findings. {summary}"
    write_report(report_path, status, summary, findings)


if __name__ == "__main__":
    main()
