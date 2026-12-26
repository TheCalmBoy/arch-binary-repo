"""Deterministic updates for custom packages pinned to GitHub Releases.

Version, asset, and checksum handling is fully deterministic; no model is
consulted here. The LLM repair path only runs when the resulting recipe
fails to build and no known deterministic repair applies, and it receives
the evidence bundle recorded in UPDATE_EVIDENCE (release, diff, versions).

A deterministic refusal (downgrade, missing asset/checksum, no matching
release) is a first-class outcome: evidence is recorded in UPDATE_EVIDENCE
under the package with ``refused: true``, ``updates.json`` is written, the
``refused`` workflow output is set, and the run exits non-zero.  It is never
a silent green no-op that leaves the package stale forever.
"""

import difflib
import functools
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "packages"
NAME = re.compile(r"^[A-Za-z0-9._+-]+$")
SHA256 = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
UPDATE_EVIDENCE = {}
REFUSALS = {}
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PKGVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+]*$")


def _request(url, accept=None):
    headers = {"User-Agent": "personal-arch-repo-updater/1"}
    if accept:
        headers["Accept"] = accept
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def get_json(url):
    with urllib.request.urlopen(
            _request(url, "application/vnd.github+json"), timeout=30) as response:
        raw = response.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError(f"response too large: {url}")
    return json.loads(raw.decode("utf-8"))


def get_text(url):
    with urllib.request.urlopen(_request(url), timeout=30) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError(f"response too large: {url}")
    return raw.decode("utf-8")


def _vercmp_segment(left, right):
    """pacman/rpmvercmp comparison of one version component."""
    # Segment-wise: split into digit/alpha runs, digits compare numerically
    # and sort after alpha, a trailing alpha segment is a prerelease.
    def runs(value):
        return re.findall(r"\d+|[A-Za-z]+", value)
    left_runs, right_runs = runs(left), runs(right)
    for a, b in zip(left_runs, right_runs):
        if a == b:
            continue
        if a.isdigit() and b.isdigit():
            return 1 if int(a) > int(b) else -1
        if a.isdigit() != b.isdigit():
            return 1 if a.isdigit() else -1
        return 1 if a > b else -1
    if len(left_runs) == len(right_runs):
        return 0
    longer, sign = (left_runs, 1) if len(left_runs) > len(right_runs) else (right_runs, -1)
    extra = longer[min(len(left_runs), len(right_runs)):]
    # Extra numeric segment = newer (1.0.1 > 1.0); extra alpha = prerelease
    # (1.0rc1 < 1.0), matching pacman vercmp.
    return sign if extra[0].isdigit() else -sign


def vercmp(left, right):
    """pacman vercmp: epoch, then pkgver, then pkgrel.  -1/0/1."""
    def split(value):
        epoch, sep, rest = str(value).partition(":")
        if not sep:
            epoch, rest = "0", str(value)
        pkgver, dash, pkgrel = rest.rpartition("-")
        if not dash:
            pkgver, pkgrel = rest, "0"
        return epoch, pkgver, pkgrel
    left_epoch, left_ver, left_rel = split(left)
    right_epoch, right_ver, right_rel = split(right)
    for a, b in ((left_epoch, right_epoch), (left_ver, right_ver), (left_rel, right_rel)):
        result = _vercmp_segment(a, b)
        if result:
            return result
    return 0


def latest_release(repo, include_prereleases, version_format=None):
    """The highest-versioned release by vercmp, never API order.

    A maintenance-branch hotfix published after a newer release must not
    become "latest" and downgrade the signed repo.  Candidates whose tag
    does not parse under the configured format are ignored for ranking; if
    none parse, the first candidate is returned so update_package raises
    the precise unsafe-tag error instead of silently skipping.
    """
    if not isinstance(repo, str) or not _REPO.fullmatch(repo):
        raise ValueError(f"invalid github_repo: {repo!r}")
    candidates = []
    for page in range(1, 11):
        releases = get_json(
            f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}")
        if not isinstance(releases, list):
            raise ValueError(f"unexpected GitHub releases payload for {repo}")
        candidates.extend(
            release for release in releases
            if isinstance(release, dict) and not release.get("draft")
            and (include_prereleases or not release.get("prerelease")))
        if len(releases) < 100:
            break
    if not candidates:
        return None
    if not version_format:
        return candidates[0]
    ranked = []
    for release in candidates:
        tag = release.get("tag_name", "")
        if not isinstance(tag, str) or not NAME.fullmatch(tag):
            continue
        try:
            ranked.append((package_version(tag, version_format), release))
        except ValueError:
            continue
    if not ranked:
        return candidates[0]
    return max(ranked, key=functools.cmp_to_key(
        lambda a, b: vercmp(a[0], b[0])))[1]


def package_version(tag, version_format):
    if version_format == "v-strip":
        if not tag.startswith("v"):
            raise ValueError(f"expected a v-prefixed release tag, got {tag!r}")
        version = tag[1:]
    elif version_format == "v-dash-to-dot":
        if not tag.startswith("v"):
            raise ValueError(f"expected a v-prefixed release tag, got {tag!r}")
        version = tag[1:].replace("-", ".")
    else:
        raise ValueError(f"unsupported release_version_format: {version_format!r}")
    # A hyphen is the pkgrel separator in Arch: v1.0-beta must not become
    # pkgver=1.0-beta, a recipe makepkg rejects.
    if not _PKGVER.fullmatch(version) or ".." in version:
        raise ValueError(f"unsafe version derived from release tag {tag!r}")
    return version


def _assets(release):
    assets = release.get("assets") if isinstance(release, dict) else None
    if not isinstance(assets, list):
        return {}
    return {asset["name"]: asset for asset in assets
            if isinstance(asset, dict) and isinstance(asset.get("name"), str)}


def release_checksum(release, checksum_asset, package_asset):
    assets = _assets(release)
    if package_asset not in assets or checksum_asset not in assets:
        return None
    url = assets[checksum_asset].get("browser_download_url")
    if not isinstance(url, str) or not url:
        return None
    contents = get_text(url)
    for line in contents.splitlines():
        match = SHA256.fullmatch(line)
        if match:
            entry = match.group(2).strip()
            # Entries are often "./name" or "dist/name" for asset "name".
            if entry == package_asset or entry.rsplit("/", 1)[-1] == package_asset:
                return match.group(1).lower()
    return None


def _refuse(folder, reason, evidence):
    evidence = {"refused": True, "reason": reason, **evidence}
    UPDATE_EVIDENCE[folder.name] = evidence
    REFUSALS[folder.name] = reason
    return f"{folder.name}: {reason}; deterministic update refused; " \
           "LLM fallback evidence bundle recorded in updates.json"


def replace_one(contents, pattern, replacement, description):
    updated, count = re.subn(pattern, replacement, contents, count=1, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"could not update exactly one {description}")
    return updated


def unquote(value):
    """Strip one layer of shell quoting: pkgver='0.3.1' means 0.3.1."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def parse_assignment(contents, field):
    """Read a simple top-level PKGBUILD assignment, quoted or not."""
    match = re.search(rf"(?m)^{field}=([^\s#]+)", contents)
    return unquote(match.group(1)) if match else None


def parse_pkgrel(contents):
    raw = parse_assignment(contents, "pkgrel")
    if raw is None:
        return None
    # pkgrel may carry a decimal fraction (1.1); only the integer part is
    # ours to increment, and a reset on a new pkgver is always plain 1.
    return int(raw.split(".", 1)[0]) if raw.split(".", 1)[0].isdigit() else None


def replace_all_version(text, old_version, new_version):
    """Replace every occurrence of the old version, not just the first.

    Asset URLs normally contain the version twice (tag in the path, version
    in the filename); a first-occurrence replace freezes the second one and
    the next update points at a file that does not exist.
    """
    if not old_version or old_version == new_version:
        return text
    # Bounded so 1.0 -> 1.0.1 does not rewrite the new version it just wrote,
    # and 0.3.1 does not match inside 0.3.10 or 10.3.1.
    pattern = re.compile(rf"(?<![0-9.]){re.escape(old_version)}(?![0-9]|\.[0-9])")
    return pattern.sub(new_version, text)


def expand_pattern(pattern, version, tag, old_version):
    """Expand {pkgver}/{tag}, then fix any literal old version left behind.

    Patterns generated from a concrete URL can still carry a hardcoded copy
    of the version they were generated from (pacz-0.3.1-1-...); replacing
    every remaining occurrence makes such a pattern update correctly
    instead of 404ing on the next release.
    """
    if not isinstance(pattern, str):
        raise ValueError(f"release pattern must be a string: {pattern!r}")
    try:
        expanded = pattern.format(pkgver=version, tag=tag)
    except (KeyError, IndexError, ValueError) as error:
        raise ValueError(f"invalid release pattern {pattern!r}: {error}") from error
    return replace_all_version(expanded, old_version, version)



def _array_span(contents, field):
    """(body_start, body_end) of the single top-level `field=(...)` array.

    Multiline arrays are the norm for multi-source recipes (muselink-bin
    ships a .deb plus a SKIP-checksummed LICENSE); a one-line regex froze
    such a package forever.  Quotes and comments are honoured so a `)`
    inside a token does not end the array early.
    """
    matches = list(re.finditer(rf"(?m)^{re.escape(field)}\+?=\(", contents))
    if len(matches) != 1:
        raise ValueError(f"could not update exactly one PKGBUILD {field} array")
    start = matches[0].end()
    depth, quote, index = 1, None, start
    while index < len(contents) and depth:
        char = contents[index]
        if quote:
            if char == quote and contents[index - 1] != "\\":
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == start or contents[index - 1] in " \t\n("):
            newline = contents.find("\n", index)
            index = len(contents) if newline < 0 else newline
            continue
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if not depth:
                break
        index += 1
    if depth:
        raise ValueError(f"PKGBUILD has an unterminated {field}=(...) array")
    return start, index


def _array_token_spans(contents, field):
    """(token, start, end) per array token, spans bounding the bare token."""
    start, end = _array_span(contents, field)
    body, tokens, index = contents[start:end], [], 0
    while index < len(body):
        char = body[index]
        if char in " \t\r\n":
            index += 1
        elif char == "#":
            newline = body.find("\n", index)
            index = len(body) if newline < 0 else newline + 1
        elif char in "'\"":
            close = body.find(char, index + 1)
            if close < 0:
                raise ValueError(f"unterminated quote in PKGBUILD {field} array")
            tokens.append((body[index + 1:close], start + index + 1, start + close))
            index = close + 1
        else:
            close = index
            while close < len(body) and body[close] not in " \t\r\n#":
                close += 1
            tokens.append((body[index:close], start + index, start + close))
            index = close
    return tokens


def first_sha256sum(contents):
    """The first real (non-SKIP) sha256sums entry, or None."""
    try:
        tokens = _array_token_spans(contents, "sha256sums")
    except ValueError:
        return None
    for token, _, _ in tokens:
        if re.fullmatch(r"[0-9a-fA-F]{64}", token):
            return token.lower()
    return None


def replace_first_sha256sum(contents, checksum):
    """Replace the asset checksum, preserving SKIP/other entries and layout."""
    for token, start, end in _array_token_spans(contents, "sha256sums"):
        if re.fullmatch(r"[0-9a-fA-F]{64}", token):
            return contents[:start] + checksum + contents[end:]
    raise ValueError("could not update exactly one PKGBUILD SHA-256")


def replace_first_source(contents, new_source):
    """Replace the first source token, preserving any further sources.

    A templated first token (`muselink-${pkgver}.deb::...v${pkgver}/...`)
    already moves with pkgver and literal old versions were rewritten by
    replace_all_version, so it is left exactly as authored; only a literal
    first token is pointed at the new asset.
    """
    tokens = _array_token_spans(contents, "source")
    if not tokens:
        raise ValueError("could not update exactly one PKGBUILD source")
    token, start, end = tokens[0]
    if "$" in token:
        return contents
    return contents[:start] + new_source + contents[end:]


def replace_first_srcinfo_sha256sum(srcinfo, checksum):
    """Replace the first real .SRCINFO sha256sums line, preserving SKIP."""
    lines = list(re.finditer(r"(?m)^(\s*sha256sums\s*=\s*)(\S+)[ \t]*$", srcinfo))
    for line in lines:
        if re.fullmatch(r"[0-9a-fA-F]{64}", line.group(2)):
            return srcinfo[:line.start(2)] + checksum + srcinfo[line.end(2):]
    raise ValueError("could not update exactly one .SRCINFO SHA-256")


def truthy(value):
    """package.toml booleans only: the string "false" is not true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise ValueError(f"expected a boolean in package.toml, got {value!r}")


def _atomic_write(path, text):
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def update_package(folder, data):
    repo = data.get("github_repo")
    release = latest_release(repo, truthy(data.get("include_prereleases", False)),
                             data.get("release_version_format", ""))
    if release is None:
        return _refuse(folder, "no matching GitHub release found",
                       {"repository": repo, "release_tag": None})

    tag = release.get("tag_name", "")
    if not isinstance(tag, str) or not NAME.fullmatch(tag):
        raise ValueError(f"{folder.name}: unsafe release tag {tag!r}")
    version = package_version(tag, data.get("release_version_format", ""))

    pkgbuild_path = folder / "PKGBUILD"
    srcinfo_path = folder / ".SRCINFO"
    if folder.is_symlink() or pkgbuild_path.is_symlink() or srcinfo_path.is_symlink():
        raise ValueError(f"{folder.name}: refusing symlinked recipe path")
    pkgbuild = pkgbuild_path.read_text(encoding="utf-8")
    srcinfo = srcinfo_path.read_text(encoding="utf-8")
    current = parse_assignment(pkgbuild, "pkgver")
    if current is None:
        raise ValueError(f"{folder.name}: PKGBUILD has no simple pkgver assignment")
    current_pkgrel = parse_pkgrel(pkgbuild)
    if current_pkgrel is None:
        raise ValueError(f"{folder.name}: PKGBUILD has no simple pkgrel assignment")

    if vercmp(version, current) < 0:
        # Never write a downgrade: latest-by-vercmp is already below the
        # catalog (upstream removed/re-cut the newer release).
        return _refuse(
            folder, f"latest release {tag} ({version}) is older than the "
                    f"catalog version {current}; refusing to downgrade",
            {"repository": repo, "release_tag": tag, "version": version,
             "previous_version": current, "previous_pkgrel": current_pkgrel,
             "release_notes": str(release.get("body", ""))[:7000],
             "asset_names": sorted(_assets(release))})

    asset_name = expand_pattern(data["release_asset"], version, tag, current)
    if data.get("checksum_asset"):
        checksum_asset = expand_pattern(data["checksum_asset"], version, tag, current)
        checksum = release_checksum(release, checksum_asset, asset_name)
    else:
        # No upstream checksum manifest: use the SHA-256 digest GitHub
        # itself records for the release asset. Same trust anchor as the
        # download URL, and it keeps tracking alive instead of freezing.
        checksum_asset = "GitHub asset digest"
        asset = _assets(release).get(asset_name) or {}
        digest = asset.get("digest") or ""
        checksum = digest.removeprefix("sha256:") if re.fullmatch(
            r"sha256:[0-9a-f]{64}", digest) else None
    if checksum is None:
        return _refuse(
            folder, f"release {tag} lacks {asset_name} or its SHA-256 entry "
                    f"in {checksum_asset}",
            {"repository": repo, "release_tag": tag, "version": version,
             "previous_version": current, "previous_pkgrel": current_pkgrel,
             "expected_asset": asset_name, "checksum_asset": checksum_asset,
             "asset_names": sorted(_assets(release)),
             "release_notes": str(release.get("body", ""))[:7000]})

    recorded = first_sha256sum(pkgbuild)
    if current == version and recorded == checksum:
        # Already current: preserve pkgrel exactly as the maintainer left it.
        return f"{folder.name}: already at {version}"
    # New pkgver resets pkgrel to 1. The same pkgver with different bytes
    # (a re-cut release) must still reach installed users, so pkgrel is
    # incremented instead of republishing the same version silently.
    new_pkgrel = 1 if current != version else current_pkgrel + 1

    # Evidence is built and validated before any file is touched, so a
    # missing download URL cannot leave a half-updated recipe behind.
    asset = _assets(release).get(asset_name) or {}
    asset_url = asset.get("browser_download_url")
    if not isinstance(asset_url, str) or not asset_url:
        return _refuse(folder, f"release asset {asset_name} has no download URL",
                       {"repository": repo, "release_tag": tag, "version": version,
                        "previous_version": current, "expected_asset": asset_name,
                        "asset_names": sorted(_assets(release))})

    original_pkgbuild, original_srcinfo = pkgbuild, srcinfo
    # Move literal copies of the old version first (source URL tag+filename,
    # provides pin, _version variable), then set the parsed fields: doing it
    # the other way rewrote the pkgrel just reset (1 -> 2 updating 1.0->2.0).
    pkgbuild = replace_all_version(pkgbuild, current, version)
    srcinfo = replace_all_version(srcinfo, current, version)
    pkgbuild = replace_one(pkgbuild, r"^pkgver=[^\n]+$", f"pkgver={version}", "PKGBUILD pkgver")
    pkgbuild = replace_one(pkgbuild, r"^pkgrel=[^\n]+$", f"pkgrel={new_pkgrel}", "PKGBUILD pkgrel")
    # Multiline arrays (muselink-bin: .deb sum + SKIP LICENSE sum, two
    # sources) update their first/asset entry only; the rest is preserved.
    pkgbuild = replace_first_sha256sum(pkgbuild, checksum)

    if data.get("srcinfo_source"):
        new_source = expand_pattern(data["srcinfo_source"], version, tag, current)
        pkgbuild = replace_first_source(pkgbuild, new_source)

    tag_variable = data.get("tag_variable")
    if tag_variable:
        if not isinstance(tag_variable, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tag_variable):
            raise ValueError(f"{folder.name}: invalid tag_variable {tag_variable!r}")
        prefix = data.get("tag_variable_strip_prefix", "")
        if prefix and not tag.startswith(prefix):
            raise ValueError(f"{folder.name}: release tag {tag!r} lacks configured prefix {prefix!r}")
        variable_value = tag[len(prefix):] if prefix else tag
        pkgbuild = replace_one(
            pkgbuild,
            rf"^{re.escape(tag_variable)}=.*$",
            f"{tag_variable}='{variable_value}'",
            f"PKGBUILD {tag_variable}",
        )

    srcinfo = replace_one(srcinfo, r"^(\s*pkgver\s*=\s*).+$", rf"\g<1>{version}", ".SRCINFO pkgver")
    srcinfo = replace_one(srcinfo, r"^(\s*pkgrel\s*=\s*).+$", rf"\g<1>{new_pkgrel}", ".SRCINFO pkgrel")
    if data.get("srcinfo_source"):
        new_source = expand_pattern(data["srcinfo_source"], version, tag, current)
        srcinfo = replace_one(srcinfo, r"^(\s*source\s*=\s*).+$", lambda _: "\tsource = " + new_source, ".SRCINFO source")
    srcinfo = replace_first_srcinfo_sha256sum(srcinfo, checksum)

    diff = "".join(
        difflib.unified_diff(
            (original_pkgbuild + original_srcinfo).splitlines(keepends=True),
            (pkgbuild + srcinfo).splitlines(keepends=True),
            fromfile=f"packages/{folder.name}/ (before)",
            tofile=f"packages/{folder.name}/ (after)",
        )
    )
    evidence = {
        "repository": repo,
        "release_tag": tag,
        "release_notes": str(release.get("body", ""))[:7000],
        "asset_name": asset_name,
        "asset_url": asset_url,
        "asset_sha256": checksum,
        "previous_version": current,
        "previous_pkgrel": current_pkgrel,
        "version": version,
        "pkgrel": new_pkgrel,
        "recipe_diff": diff[:6000],
    }
    _atomic_write(pkgbuild_path, pkgbuild)
    try:
        _atomic_write(srcinfo_path, srcinfo)
    except BaseException:
        _atomic_write(pkgbuild_path, original_pkgbuild)
        raise
    UPDATE_EVIDENCE[folder.name] = evidence
    return f"{folder.name}: updated to {version} ({tag}), SHA-256 matches {checksum_asset}"


def main():
    updates, errors = [], []
    # A stale bundle from a previous run must never be picked up as fresh.
    try:
        Path("updates.json").unlink(missing_ok=True)
    except OSError:
        pass
    if not PACKAGES.is_dir():
        print(f"packages directory missing: {PACKAGES}", file=sys.stderr)
        raise SystemExit(2)
    for folder in sorted(PACKAGES.iterdir()):
        if folder.is_symlink() or not folder.is_dir() \
                or not (folder / "package.toml").is_file():
            continue
        try:
            data = tomllib.loads((folder / "package.toml").read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "github_repo" not in data \
                    or "release_asset" not in data \
                    or data.get("updater_opt_out") is True:
                continue
            result = update_package(folder, data)
            print(result)
            if result.startswith(f"{folder.name}: updated to "):
                updates.append(folder.name)
        except Exception as error:  # one bad package must not strand the rest
            errors.append(f"{folder.name}: {type(error).__name__}: {error}")
            UPDATE_EVIDENCE.setdefault(folder.name, {
                "refused": True, "reason": f"{type(error).__name__}: {error}"})
            REFUSALS.setdefault(folder.name, str(error))
    refused = sorted(REFUSALS)
    summary = "\n".join([
        *errors,
        *(f"Refused: {name}: {REFUSALS[name]}" for name in refused
          if not any(error.startswith(f"{name}:") for error in errors)),
        *(f"Updated: {name}" for name in updates),
    ]) or "No upstream updates found."
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary_file:
            summary_file.write("## Upstream release check\n\n" + summary + "\n")
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"changed={'true' if updates else 'false'}\n")
            output.write(f"packages={','.join(updates)}\n")
            output.write(f"refused={','.join(refused)}\n")
    if UPDATE_EVIDENCE:
        Path("updates.json").write_text(
            json.dumps(UPDATE_EVIDENCE, ensure_ascii=False), encoding="utf-8")
    if errors or refused:
        # Evidence + outputs are already written for the LLM/workflow; the
        # non-zero exit is what makes a refusal impossible to ignore.  Any
        # verified updates are on disk and re-derive deterministically.
        for name in refused:
            print(f"::error::upstream update refused for {name}: {REFUSALS[name]}")
        raise SystemExit(2)


if __name__ == "__main__":
    main()
