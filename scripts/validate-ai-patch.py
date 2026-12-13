#!/usr/bin/env python3
"""Apply a bounded JSON patch returned by the AI router."""
import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOWED = {"PKGBUILD", ".SRCINFO", "package.toml", "README.md", "install.sh"}
MAX_FILE_BYTES = 24 * 1024
MAX_TOTAL_BYTES = 32 * 1024


def main():
    if len(sys.argv) not in {3, 4}:
        raise SystemExit("usage: validate-ai-patch.py PKGBASE RESPONSE.json [EVIDENCE.json]")
    pkgbase, response_path = sys.argv[1:]
    if not re.fullmatch(r"[A-Za-z0-9@._+-]{1,64}", pkgbase):
        raise SystemExit("invalid package base")
    response = json.loads(Path(response_path).read_text(encoding="utf-8"))
    if response.get("status") != "ok" or not isinstance(response.get("changes"), list):
        raise SystemExit("router did not return a usable patch")
    if not 1 <= len(response["changes"]) <= 8:
        raise SystemExit("patch must contain between 1 and 8 files")
    folder = ROOT / "packages" / pkgbase
    seen, total = set(), 0
    for change in response["changes"]:
        if not isinstance(change, dict) or not isinstance(change.get("path"), str) or not isinstance(change.get("content"), str):
            raise SystemExit("invalid patch entry")
        path = Path(change["path"])
        if path.parts[:2] != ("packages", pkgbase) or len(path.parts) != 3 or path.name not in ALLOWED:
            raise SystemExit(f"patch path is outside the package allowlist: {path}")
        data = change["content"].encode("utf-8")
        total += len(data)
        if len(data) > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES or path.name in seen:
            raise SystemExit("patch exceeds size limits or repeats a file")
        if b"\x00" in data:
            raise SystemExit("patch contains a NUL byte")
        seen.add(path.name)
        (folder / path.name).write_bytes(data)
    required = {"PKGBUILD", ".SRCINFO", "package.toml"}
    present = {path.name for path in folder.iterdir() if path.is_file()}
    if not required.issubset(present):
        raise SystemExit("package recipe is missing PKGBUILD, .SRCINFO, or package.toml")
    try:
        metadata = tomllib.loads((folder / "package.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise SystemExit(f"invalid package.toml: {error}") from error
    if metadata.get("pkgbase") != pkgbase:
        raise SystemExit("package.toml pkgbase does not match the requested package")
    srcinfo = (folder / ".SRCINFO").read_text(encoding="utf-8")
    if not any(line.partition("=")[0].strip() == "pkgbase" and line.partition("=")[2].strip() == pkgbase for line in srcinfo.splitlines()):
        raise SystemExit(".SRCINFO pkgbase does not match the requested package")
    evidence_path = Path(sys.argv[3]) if len(sys.argv) > 3 else None
    if evidence_path:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        pkgbuild = (folder / "PKGBUILD").read_text(encoding="utf-8")
        checksum = evidence.get("asset_sha256")
        asset_url = evidence.get("asset_url")
        if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum) or checksum not in pkgbuild or checksum not in srcinfo:
            raise SystemExit("PKGBUILD and .SRCINFO must retain the verified upstream SHA-256")
        if not isinstance(asset_url, str) or asset_url not in pkgbuild or asset_url not in srcinfo:
            raise SystemExit("PKGBUILD and .SRCINFO must retain the exact verified upstream asset URL")
    print(response.get("summary", "Candidate package files prepared."))


if __name__ == "__main__":
    main()
