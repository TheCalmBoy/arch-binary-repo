#!/usr/bin/env python3
"""Validate and apply a bounded JSON patch returned by the AI router."""
import json
import re
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_metadata  # noqa: E402
import rationale as why  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
ALLOWED = {"PKGBUILD", ".SRCINFO", "package.toml", "README.md", "install.sh"}
MAX_FILE_BYTES = 24 * 1024
MAX_TOTAL_BYTES = 32 * 1024


def allowed(name):
    return name in ALLOWED or name.endswith((".install", ".patch", ".service", ".desktop", ".conf"))


def write_rationale(pkgbase, title, recorded):
    """Record the reasoning next to the recipe so the next run can read it."""
    if recorded is None:
        return
    path = ROOT / "packages" / pkgbase / why.RATIONALE_NAME
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    path.write_text(why.merge(existing, why.render_section(title, recorded)), encoding="utf-8")


def main():
    if len(sys.argv) not in {3, 4}:
        raise SystemExit("usage: validate-ai-patch.py PKGBASE RESPONSE.json [EVIDENCE.json|--review]")
    pkgbase, response_path = sys.argv[1:3]
    review = len(sys.argv) == 4 and sys.argv[3] == "--review"
    evidence_path = Path(sys.argv[3]) if len(sys.argv) == 4 and not review else None
    if not re.fullmatch(r"[A-Za-z0-9@._+-]{1,64}", pkgbase):
        raise SystemExit("invalid package base")
    response = json.loads(Path(response_path).read_text(encoding="utf-8"))
    if response.get("status") != "ok" or not isinstance(response.get("changes"), list):
        raise SystemExit("router did not return a usable patch")
    changes = response["changes"]
    valid_count = 0 <= len(changes) <= 8 if review else 1 <= len(changes) <= 8
    if not valid_count:
        raise SystemExit("review patch must contain at most 8 files" if review else "patch must contain between 1 and 8 files")
    changes_for_reasoning = response.get("changes") or []
    findings_for_reasoning = response.get("findings") if review else []
    try:
        recorded_reasoning = why.validate(response.get("rationale"),
                                          require_items=bool(changes_for_reasoning or findings_for_reasoning))
    except why.RationaleError as error:
        raise SystemExit(f"router response has an unusable rationale: {error}") from error

    if review and (not isinstance(response.get("findings"), list) or len(response["findings"]) > 12):
        raise SystemExit("review response has invalid findings")
    if review:
        for finding in response["findings"]:
            if (not isinstance(finding, dict) or finding.get("severity") not in {"high", "medium", "low", "info"}
                    or not isinstance(finding.get("path"), str)
                    or not finding["path"].startswith(f"packages/{pkgbase}/")
                    or not (finding.get("line") is None or isinstance(finding.get("line"), int) and finding["line"] > 0)
                    or not isinstance(finding.get("issue"), str) or not finding["issue"].strip() or len(finding["issue"]) > 600
                    or not isinstance(finding.get("recommendation"), str) or not finding["recommendation"].strip() or len(finding["recommendation"]) > 600
                    or not isinstance(finding.get("confidence"), (int, float)) or not 0 <= finding["confidence"] <= 1):
                raise SystemExit("review response contains an invalid finding")

    folder = ROOT / "packages" / pkgbase
    pending, seen, total = [], set(), 0
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("path"), str) or not isinstance(change.get("content"), str):
            raise SystemExit("invalid patch entry")
        path = Path(change["path"])
        if path.parts[:2] != ("packages", pkgbase) or len(path.parts) != 3 or not allowed(path.name):
            raise SystemExit(f"patch path is outside the package allowlist: {path}")
        if path.name == "package.toml":
            raise SystemExit("AI cannot edit repository release-tracking metadata")
        data = change["content"].encode("utf-8")
        total += len(data)
        if len(data) > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES or path.name in seen:
            raise SystemExit("patch exceeds size limits or repeats a file")
        if b"\x00" in data:
            raise SystemExit("patch contains a NUL byte")
        target = ROOT / path
        if target.is_symlink() or not target.is_file():
            raise SystemExit(f"patch may only replace an existing regular file: {path}")
        seen.add(path.name)
        pending.append((target, data))

    staged = {name: (folder / name).read_bytes() for name in ("PKGBUILD", ".SRCINFO", "package.toml")}
    staged.update({target.name: data for target, data in pending})
    try:
        metadata = tomllib.loads(staged["package.toml"].decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise SystemExit(f"invalid package.toml: {error}") from error
    if metadata.get("pkgbase") != pkgbase:
        raise SystemExit("package.toml pkgbase does not match the requested package")
    try:
        # -bin marks an upstream binary repack; a source build keeps its real name.
        package_metadata.enforce_naming(metadata.get("build_method"), pkgbase)
    except (ValueError, TypeError) as error:
        raise SystemExit(f"package naming does not match its build method: {error}") from error
    srcinfo = staged[".SRCINFO"].decode("utf-8")
    if not any(line.partition("=")[0].strip() == "pkgbase" and line.partition("=")[2].strip() == pkgbase for line in srcinfo.splitlines()):
        raise SystemExit(".SRCINFO pkgbase does not match the requested package")
    if evidence_path:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        pkgbuild = staged["PKGBUILD"].decode("utf-8")
        checksum = evidence.get("asset_sha256")
        asset_url = evidence.get("asset_url")
        if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum) or checksum not in pkgbuild or checksum not in srcinfo:
            raise SystemExit("PKGBUILD and .SRCINFO must retain the verified upstream SHA-256")
        if not isinstance(asset_url, str) or asset_url not in pkgbuild or asset_url not in srcinfo:
            raise SystemExit("PKGBUILD and .SRCINFO must retain the exact verified upstream asset URL")
    for target, data in pending:
        target.write_bytes(data)
    write_rationale(pkgbase, "AI review" if review else "AI repair", recorded_reasoning)
    print(response.get("summary", "Candidate package files prepared."))


if __name__ == "__main__":
    main()
