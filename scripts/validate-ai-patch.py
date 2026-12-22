"""Validate and apply a bounded JSON patch returned by the AI router.

Deterministic gate first, LLM fallback only: this classifier decides, with no
human review ever. A patch that introduces/changes a root scriptlet, package
relations, extra sources, network fetches, or setuid modes is rejected
autonomously and the caller falls back to the deterministic recipe.
Naming rule: the -bin suffix is only for upstream-binary repacks; source builds use the plain name without -bin.
"""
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

NAMING_RULE = ("Naming rule: the -bin suffix is only for upstream-binary repacks; "
               "source builds use the plain name without -bin.")
# Fields an AI patch may never introduce or change: they decide what pacman
# runs as root (.install/install=) or which other packages this one displaces.
FORBIDDEN_FIELDS = ("install", "replaces", "provides", "conflicts", "backup")
IDENTITY_FIELDS = ("pkgbase", "pkgname")
CHECKSUM_FIELDS = ("md5sums", "sha1sums", "sha224sums", "sha256sums",
                   "sha384sums", "sha512sums", "b2sums")
URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
FETCH_RE = re.compile(r"(?<![\w./-])(curl|wget|aria2c)(?![\w-])|\bgit\s+(clone|fetch|pull)\b|"
                      r"\b(pip|pip3)\s+(install|download)\b|\bnpm\s+(install|ci)\b|"
                      r"\byarn\s+(add|install)\b|\bgo\s+get\b|\bcargo\s+install\b")
PIPE_SHELL_RE = re.compile(r"\|\s*(sudo\s+)?(sh|bash|zsh|dash)\b|\beval\s+\$\(|"
                           r"\b(base64\s+(-d|--decode)|xxd\s+-r)\b[^\n]*\|")
SETUID_RE = re.compile(
    r"\bchmod\b[^\n#]*?(?:\b[ugoa]*\+s\b|\b[2467][0-7]{3}\b)|"
    r"\binstall\b[^\n#]*?(?:-[A-Za-z]*m\s*|--mode[= ])[2467][0-7]{3}\b|"
    r"\bchmod\b[^\n#]*?\b777\b")
SCRIPTLET_FN_RE = re.compile(r"(?m)^\s*(pre|post)_(install|upgrade|remove)\s*\(\s*\)")


def _tokens(text):
    """Shell-ish tokens of an array/scalar body, quotes stripped."""
    return {token.strip("\"'") for token in re.findall(r"[^\s()]+", text) if token.strip("\"'")}


def _field_values(name, content, srcinfo):
    """All values assigned to `name` in a PKGBUILD (arrays incl. +=, scalars)
    or in .SRCINFO (`name = value` lines)."""
    values = set()
    if srcinfo:
        for line in content.splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == name:
                values |= _tokens(value)
        return values
    pattern = re.compile(
        rf"(?ms)^[ \t]*{re.escape(name)}\s*\+?=\s*(\([^)]*\)|[^\n#]*)")
    for match in pattern.finditer(content):
        values |= _tokens(match.group(1))
    # Split-package functions assign e.g. provides=() inside package_<name>().
    inner = re.compile(rf"(?ms)^[ \t]+{re.escape(name)}\s*\+?=\s*(\([^)]*\)|[^\n#]*)")
    for match in inner.finditer(content):
        values |= _tokens(match.group(1))
    return values


def _introduced_lines(original, proposed):
    old = {line.strip() for line in original.splitlines() if line.strip()}
    return [line for line in proposed.splitlines()
            if line.strip() and line.strip() not in old
            and not line.strip().startswith("#")]


def _function_bodies(content):
    """(name, body) for build/package/prepare/check/package_* functions."""
    bodies = []
    for match in re.finditer(r"(?m)^(\w+)\s*\(\s*\)\s*\{", content):
        depth, index = 1, match.end()
        while index < len(content) and depth:
            depth += {"{": 1, "}": -1}.get(content[index], 0)
            index += 1
        bodies.append((match.group(1), content[match.end():index]))
    return bodies


def classify_patch(originals, proposed, evidence=None):
    """Deterministic diff classifier. Returns rejection reasons ([] = allow).

    originals/proposed map filename -> text; proposed holds only changed
    files. Bounded safe repairs (depends, pkgdesc, options, package() file
    placement, desktop/service text) pass; anything that changes root
    scriptlets, package relations, sources beyond the verified evidence,
    network behaviour, or setuid modes is rejected. No human review: the
    caller keeps the deterministic recipe instead.
    """
    evidence = evidence or {}
    reasons = []
    asset_url = evidence.get("asset_url") if isinstance(evidence.get("asset_url"), str) else ""
    checksum = evidence.get("asset_sha256") if isinstance(evidence.get("asset_sha256"), str) else ""

    for name, content in sorted(proposed.items()):
        original = originals.get(name, "")
        if content == original:
            continue
        if name.endswith(".install"):
            reasons.append(f"{name}: AI patches may not introduce or change .install scriptlets")
        for line in _introduced_lines(original, content):
            if PIPE_SHELL_RE.search(line):
                reasons.append(f"{name}: introduced pipe-to-shell/eval: {line.strip()[:80]}")
            if SETUID_RE.search(line):
                reasons.append(f"{name}: introduced setuid/setgid/world-writable chmod: {line.strip()[:80]}")

    for name in ("PKGBUILD", ".SRCINFO"):
        if name not in proposed:
            continue
        original, content = originals.get(name, ""), proposed[name]
        srcinfo = name == ".SRCINFO"
        for field in FORBIDDEN_FIELDS + IDENTITY_FIELDS:
            if _field_values(field, original, srcinfo) != _field_values(field, content, srcinfo):
                reasons.append(f"{name}: AI patches may not introduce or change {field}=")
        # Extra sources: any added source token / URL must be the verified
        # evidence asset; with no evidence, no new source at all.
        added_sources = (_field_values("source", content, srcinfo)
                         - _field_values("source", original, srcinfo))
        for token in sorted(added_sources):
            if not asset_url or asset_url not in token:
                reasons.append(f"{name}: extra source beyond verified evidence: {token[:80]}")
        added_urls = set(URL_RE.findall(content)) - set(URL_RE.findall(original))
        for url in sorted(added_urls):
            if url != asset_url:
                reasons.append(f"{name}: extra source URL beyond verified evidence: {url[:80]}")
        for field in CHECKSUM_FIELDS:
            added = _field_values(field, content, srcinfo) - _field_values(field, original, srcinfo)
            for token in sorted(added):
                if token != checksum:
                    reasons.append(f"{name}: unverified {field} entry introduced: {token[:80]}")
        if not srcinfo:
            if SCRIPTLET_FN_RE.search(content) and not SCRIPTLET_FN_RE.search(original):
                reasons.append(f"{name}: AI patches may not introduce install scriptlet functions")
            old_lines = {line.strip() for line in original.splitlines()}
            for function, body in _function_bodies(content):
                if not (function in {"build", "package", "prepare", "check"}
                        or function.startswith("package_")):
                    continue
                for line in body.splitlines():
                    stripped = line.strip()
                    if stripped and stripped not in old_lines and FETCH_RE.search(stripped):
                        reasons.append(
                            f"{name}: network fetch introduced in {function}(): {stripped[:80]}")
    return sorted(set(reasons))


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

    originals = {}
    for target, _data in pending:
        originals[target.name] = target.read_text(encoding="utf-8", errors="replace")
    for name in ("PKGBUILD", ".SRCINFO"):
        originals.setdefault(name, (folder / name).read_text(encoding="utf-8", errors="replace"))
    evidence = None
    if evidence_path:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    proposed = {target.name: data.decode("utf-8", errors="replace") for target, data in pending}
    rejections = classify_patch(originals, proposed, evidence)
    if rejections:
        raise SystemExit("deterministic diff classifier rejected the AI patch: "
                         + "; ".join(rejections))

    staged = {name: (folder / name).read_bytes() for name in ("PKGBUILD", ".SRCINFO", "package.toml")}
    staged.update({target.name: data for target, data in pending})
    try:
        metadata = tomllib.loads(staged["package.toml"].decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise SystemExit(f"invalid package.toml: {error}") from error
    if metadata.get("pkgbase") != pkgbase:
        raise SystemExit("package.toml pkgbase does not match the requested package")
    try:
        package_metadata.enforce_naming(metadata.get("build_method"), pkgbase)
    except (ValueError, TypeError) as error:
        raise SystemExit(f"package naming does not match its build method: {error}. {NAMING_RULE}") from error
    # enforce_naming only requires -bin for upstream_binary; the canonical
    # rule is both directions, so the AI gate also rejects a source build
    # carrying -bin. (package_metadata itself is outside this gate.)
    if metadata.get("build_method") == "source_build" and pkgbase.endswith("-bin"):
        raise SystemExit(f"package naming does not match its build method: {pkgbase} is a "
                         f"source build. {NAMING_RULE}")
    srcinfo = staged[".SRCINFO"].decode("utf-8")
    if not any(line.partition("=")[0].strip() == "pkgbase" and line.partition("=")[2].strip() == pkgbase for line in srcinfo.splitlines()):
        raise SystemExit(".SRCINFO pkgbase does not match the requested package")
    if evidence_path:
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
