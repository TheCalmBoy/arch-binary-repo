"""Validate and apply a bounded JSON patch returned by the AI router.

Deterministic gate first, LLM fallback only: this classifier decides, with no
human review ever. A patch that introduces/changes a root scriptlet, package
relations, identity fields or the url host, epoch/arch/validpgpkeys outside
their narrow legit transitions (arch narrowing, epoch +1, key rotation), extra
sources, network fetches or exec commands (top-level, helper, or auxiliary
file), or setuid modes is rejected autonomously and the caller falls back to
the deterministic recipe. Field comparison uses effective values: simple
variable assignments are expanded, so indirection through $_n/$_s/$_c cannot
hide a pkgname/install/source/checksum change. Comments never count as
evidence and never trigger the fetch/URL scans.
Naming rule: the -bin suffix is only for upstream-binary repacks; source builds use the plain name without -bin.
"""
import json
import re
import sys
import tomllib
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_metadata  # noqa: E402
import rationale as why  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
# Patchable basenames. package.toml is input-only (release-tracking
# metadata the model may read, never a change target at any depth).
ALLOWED = {"PKGBUILD", ".SRCINFO", "README.md", "install.sh"}
MAX_FILE_BYTES = 24 * 1024
MAX_TOTAL_BYTES = 32 * 1024

NAMING_RULE = ("Naming rule: the -bin suffix is only for upstream-binary repacks; "
               "source builds use the plain name without -bin.")
# Fields an AI patch may never introduce or change: they decide what pacman
# runs as root (.install/install=) or which other packages this one displaces.
FORBIDDEN_FIELDS = ("install", "replaces", "provides", "conflicts", "backup")
IDENTITY_FIELDS = ("pkgbase", "pkgname")
# arch/epoch/validpgpkeys have classic legit repairs (any->x86_64, adding
# epoch=1, key rotation), so they are checked by the narrow transition
# rules in _field_change_allowed() instead of a blanket ban. Mirror of
# workers/ai-router/src/patch-validation.mjs (RB3 M6 fixes).
TRANSITION_FIELDS = ("arch", "epoch", "validpgpkeys")
CHECKSUM_FIELDS = ("md5sums", "sha1sums", "sha224sums", "sha256sums",
                   "sha384sums", "sha512sums", "b2sums")
SOURCE_RE = re.compile(r"^source(?:_[A-Za-z0-9_]+)?$")
CHECKSUM_RE = re.compile(r"^(?:md5|sha1|sha224|sha256|sha384|sha512|b2)sums(?:_[A-Za-z0-9_]+)?$")
URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
HOST_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://)(?:[^/@\s]+@)?([^/:\s]+)")
# Fetch/exec names only count in command position (start, after ;|&(`,
# then/do/else, or behind a common command prefix). As bare arguments they
# are legit: `echo exec /opt/foo/foo >> wrapper`, `depends=(curl)`,
# `install -Dm755 nc "$pkgdir/usr/bin/nc"` must not read as fetch/exec.
# rsync is handled separately: local rsync is a copy, remote rsync fetches.
# Applied to quote-blanked lines; interpreter-inline code is checked on
# the raw line separately. Mirror of patch-validation.mjs.
CMD_POS = (r"(?:^\s*\(?\s*|[;|&]\s*\(?\s*|\$\(\s*|`\s*|\{(?=\s)\s*|!\s*|"
           r"\b(?:then|do|else|if|elif|while|until)\s+)"
           r"(?:(?:sudo|command|env|exec|xargs|nohup|nice|busybox)\s+|"
           r"timeout\s+\S+\s+|[A-Za-z_][A-Za-z0-9_]*=[^\s()]*\s+)*")
FETCH_RE = re.compile(
    CMD_POS + r"(?:\S*/)?(curl|wget|aria2c|nc|ncat|netcat|socat|npx|bunx|scp|sftp)(?![\w-])|"
    r"\b(?:pnpm|yarn)\s+dlx\b|\bgit\s+(clone|fetch|pull|ls-remote|submodule)\b|"
    r"\b(pip|pip3)\s+(install|download)\b|\bpython[0-9.]*\s+-m\s+pip\b|"
    r"\bnpm\s+(install|ci|exec)\b|\byarn\s+(add|install)\b|\bgo\s+(get|install)\b|"
    r"\bgo\s+mod\s+download\b|\bcargo\s+(install|fetch)\b|"
    r"\bpacman\s+-[A-Za-z]*S|\b(?:svn|hg|bzr)\s+(checkout|co|clone|export|update|pull)\b|"
    r"\bgem\s+install\b|\bcomposer\s+(require|install|update)\b|"
    r"\bssh\s+(?![-\s]*$)[^\s]+\s")
RSYNC_RE = re.compile(CMD_POS + r"(?:\S*/)?rsync(?![\w-])")
RSYNC_REMOTE_RE = re.compile(
    r"\brsync://|\S+@\S+:|\s[^\s\"']*::|\s[A-Za-z0-9][A-Za-z0-9.-]*:[^\s\"']")
INTERPRETER_RE = re.compile(
    r"\b(python[0-9.]*|perl|ruby|node|php)\b[^\n]*"
    r"\b(urllib|urlretrieve|requests|http\.client|socket|os\.system|subprocess|"
    r"system\s*\(|exec\s*\(|eval\s*\(|fetch\s*\(|LWP|open-uri|Net::HTTP)\b")
PIPE_SHELL_RE = re.compile(
    r"\|\s*(sudo\s+)?(\S+/)?(sh|bash|zsh|dash|python[0-9.]*|perl|ruby|node)\b|"
    r"(?<![\w-])eval(?![\w-])|"
    r"\b(base64\s+(-d|--decode)|xxd\s+-r)\b[^\n]*\|")
EXEC_RE = re.compile(
    CMD_POS + r"(?:exec\s+\S|(?:\S*/)?(sh|bash|zsh|dash)\s+-c\b|"
    r"(?:\S*/)?(python[0-9.]*|perl|ruby|node|php)\s+-[ce]\b)")
SETUID_RE = re.compile(
    r"\bchmod\b[^\n#]*?(?:\b[ugoa]*\+s\b|\b[ugoa]*[+=]rwx\b|\b[0-7]*[2467][0-7]{3}\b|\b0?777\b|\b0?666\b)|"
    r"\binstall\b[^\n#]*?(?:-[A-Za-z]*m\s*|--mode[= ])[0-7]*[2467][0-7]{3}\b|"
    r"\binstall\b[^\n#]*?(?:-[A-Za-z]*m\s*|--mode[= ])0?[67]66\b|"
    r"\bsetcap\b|\bcp\b[^\n#]*--preserve(?:=[^\s]*)?\b[^\n#]*\bmode\b")
SCRIPTLET_FN_RE = re.compile(r"^\s*(?:function\s+)?(pre|post)_(install|upgrade|remove)\s*(?:\(\s*\))?\s*\{")
ASSIGN_RE = re.compile(
    r"(?:^|[;\s])(?:(?:declare|typeset|local|export|readonly)\s+(?:-[A-Za-z]+\s+)*)?"
    r"([A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]*\])?\s*(\+?=)\s*")
VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)([^}]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
EXECUTABLE_SUFFIXES = (".install", ".service", ".desktop", ".patch", ".conf")


def _tokens(text):
    """Shell-ish tokens of an array/scalar body, quotes stripped."""
    return [token.strip("\"'") for token in re.findall(r"[^\s()]+", text)
            if token.strip("\"'")]


def _strip_comment(line):
    """Drop a trailing # comment outside quotes; full-line comments -> ''."""
    quote = None
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t;"):
            return line[:index]
    return line


def _code_lines(content):
    """Lines with comments removed (comment text is never evidence)."""
    return [_strip_comment(line) for line in content.splitlines()]


def _blank_quotes(line):
    return re.sub(r"'[^']*'|\"[^\"]*\"", "''", line)


def _parse_assignments(content):
    """All assignments as {name: [raw tokens]}, in order, += appended.

    Finds assignments at line start, after ';', and behind
    declare/typeset/local/export/readonly; array bodies are scanned with
    quote awareness so a ')' inside quotes does not truncate. Comment
    lines are ignored. Eval'd assignments are found because the search
    does not blank quotes (the eval itself is rejected separately).
    """
    assignments = {}
    every = {}
    text = "\n".join(_code_lines(content))
    for match in ASSIGN_RE.finditer(text):
        name, operator = match.group(1), match.group(2)
        rest = text[match.end():]
        if rest.startswith("("):
            depth, quote, index = 0, None, 0
            while index < len(rest):
                char = rest[index]
                if quote:
                    if char == quote:
                        quote = None
                elif char in "\"'":
                    quote = char
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0:
                        break
                index += 1
            values = _tokens(rest[1:index])
        else:
            values = _tokens(rest.split("\n", 1)[0].split(";", 1)[0])[:1]
        # Every occurrence is kept: a conditional branch assigning
        # provides=('evil') must not be hidden by a later branch
        # assigning provides=('foo') (last-wins effective value).
        every.setdefault(name, []).append(values)
        if operator == "+=" and name in assignments:
            assignments[name] = assignments[name] + values
        else:
            assignments[name] = values
    assignments["\x00all"] = every
    return assignments


def _glob_to_regex(pattern, anchored=None):
    """Shell glob -> regex source, anchored at start/end when asked."""
    out = ""
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            out += ".*"
        elif char == "?":
            out += "."
        elif char == "[":
            close = pattern.find("]", index + 1)
            if close > index + 1:
                body = pattern[index + 1:close]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out += f"[{body}]"
                index = close
            else:
                out += r"\["
        else:
            out += re.escape(char)
        index += 1
    if anchored == "start":
        return f"^{out}"
    if anchored == "end":
        return f"{out}$"
    return out


def _apply_expansion(value, suffix, assignments, depth):
    """Apply a ${var<op>...} suffix, or None for an unmodelled operator
    (the caller fails closed with a sentinel). Common recipe idioms must
    expand for real: source URLs built with ${pkgver//_/-}, ${pkgver%%.*}
    etc. otherwise never equal the verified asset URL and every patch to
    such a recipe is rejected. Mirror of patch-validation.mjs."""
    match = re.match(r"(//|/)(.*)$", suffix, re.S)
    if match:
        # ${var/pat/repl} / ${var//pat/repl}; repl may be empty/absent.
        rest = match.group(2)
        pattern_text, slash, replacement_text = rest.partition("/")
        pattern = _expand(pattern_text, assignments, depth + 1)
        replacement = _expand(replacement_text, assignments, depth + 1) if slash else ""
        if "\x00" in pattern or "\x00" in replacement:
            return None
        regex = _glob_to_regex(pattern)
        return re.sub(regex, lambda _m: replacement, value,
                      count=0 if match.group(1) == "//" else 1)
    match = re.match(r"(##|#|%%|%)(.*)$", suffix, re.S)
    if match:
        pattern = _expand(match.group(2), assignments, depth + 1)
        if "\x00" in pattern:
            return None
        anchored = "start" if match.group(1).startswith("#") else "end"
        # #/% remove the shortest match, ##/%% the longest.
        greedy = len(match.group(1)) == 2
        found = re.search(_glob_to_regex(pattern, anchored), value, re.S)
        if not found:
            return value
        if greedy:
            return (value[found.end():] if anchored == "start"
                    else value[:found.start()])
        full = re.compile(f"^{_glob_to_regex(pattern)}$", re.S)
        for length in range(len(value) + 1):
            candidate = (value[:length] if anchored == "start"
                         else value[len(value) - length:])
            if full.match(candidate):
                return (value[length:] if anchored == "start"
                        else value[:len(value) - length])
        return value
    match = re.fullmatch(r":(-?\d+)(?::(-?\d+))?", suffix)
    if match:
        offset = int(match.group(1))
        if offset < 0:
            offset += len(value)
        if match.group(2) is None:
            return value[offset:]
        return value[offset:offset + int(match.group(2))]
    if suffix == "^^":
        return value.upper()
    if suffix == ",,":
        return value.lower()
    if suffix == "^":
        return value[:1].upper() + value[1:]
    if suffix == ",":
        return value[:1].lower() + value[1:]
    if suffix in ("[@]", "[*]"):
        return value
    return None


def _expand(token, assignments, depth=0):
    """Expand simple $var/${var}/${var:-default}/${var//pat/repl} refs.

    Unknown variables stay as stable placeholders; command substitution
    and unmodelled parameter surgery become opaque markers carrying the
    raw text, so changing them still diffs. This is what makes
    $_n/$_s/$_c indirection compare by effective value.
    """
    if depth > 8:
        return token

    def replace(match):
        name = match.group(1) or match.group(3)
        suffix = match.group(2) or ""
        values = assignments.get(name)
        if suffix in ("[@]", "[*]"):
            # ${_p[@]} is every element, not values[0]: dropping the
            # rest hid provides=(${_p[@]}) with _p=('foo' 'evil').
            if values is None:
                return f"\x00{name}{suffix}\x00"
            return _expand(" ".join(values), assignments, depth + 1)
        index = re.fullmatch(r"\[([0-9]+)\]", suffix)
        if index:
            if values is None or int(index.group(1)) >= len(values):
                return f"\x00{name}{suffix}\x00"
            return _expand(values[int(index.group(1))], assignments, depth + 1)
        if suffix:
            fallback = re.match(r"^(:-|-|:=|=|:\?|\?|:\+|\+)(.*)$", suffix, re.S)
            if fallback:
                present = bool(values and values[0])
                if fallback.group(1).endswith("+"):
                    return (_expand(fallback.group(2), assignments, depth + 1)
                            if present else "")
                return (_expand(" ".join(values), assignments, depth + 1)
                        if present
                        else _expand(fallback.group(2), assignments, depth + 1))
            if values:
                applied = _apply_expansion(
                    _expand(" ".join(values), assignments, depth + 1),
                    suffix, assignments, depth)
                if applied is not None:
                    return applied
            return f"\x00{name}{suffix}\x00"
        if values is None:
            return f"${{{name}}}"
        return _expand(" ".join(values), assignments, depth + 1)

    expanded = VAR_REF_RE.sub(replace, token)
    if "$(" in expanded or "`" in expanded:
        return f"\x00cmd:{expanded}\x00"
    return expanded


def _field_values(name, content, srcinfo, assignments=None):
    """Effective (variable-expanded) values assigned to `name`."""
    if srcinfo:
        values = []
        for line in _code_lines(content):
            key, sep, value = line.partition("=")
            if sep and key.strip() == name:
                values.extend(_tokens(value))
        return values
    if assignments is None:
        assignments = _parse_assignments(content)
    occurrences = assignments.get("\x00all", {}).get(name)
    if occurrences is None:
        return [_expand(token, assignments) for token in assignments.get(name, [])]
    return [_expand(token, assignments)
            for values in occurrences for token in values]


def _all_field_names(content, srcinfo):
    if srcinfo:
        names = set()
        for line in _code_lines(content):
            key, sep, _value = line.partition("=")
            if sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()):
                names.add(key.strip())
        return names
    return {name for name in _parse_assignments(content) if not name.startswith("\x00")}


def _introduced(original, proposed):
    """Multiset excess lines: duplication/move counts as introduced."""
    remaining = Counter(line.strip() for line in _code_lines(original) if line.strip())
    introduced = []
    for line in _code_lines(proposed):
        stripped = line.strip()
        if not stripped:
            continue
        if remaining[stripped]:
            remaining[stripped] -= 1
        else:
            introduced.append(line)
    return introduced


def _function_ranges(content):
    """(name, start, end) char ranges for every function definition form."""
    ranges = []
    pattern = re.compile(
        r"(?m)^[ \t]*(?:function[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*"
        r"(?:\(\s*\))?[ \t]*\{")
    for match in pattern.finditer(content):
        depth, index, quote = 1, match.end(), None
        while index < len(content) and depth:
            char = content[index]
            if quote:
                if char == quote:
                    quote = None
            elif char in "\"'":
                quote = char
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
            index += 1
        ranges.append((match.group(1), match.start(), index))
    return ranges


def _top_level_lines(content):
    """Code lines outside any function body (PKGBUILD executes these)."""
    ranges = _function_ranges(content)
    lines, offset = [], 0
    for line in content.splitlines(keepends=True):
        if not any(start <= offset < end for _name, start, end in ranges):
            lines.append(_strip_comment(line.rstrip("\n")))
        offset += len(line)
    return lines


def _host_of(value):
    match = HOST_RE.match(value.strip("\"'"))
    return match.group(1).lower().rstrip(".") if match else ""


def _is_evidence_source(token, asset_url):
    return bool(asset_url) and (token == asset_url or
                                token.rsplit("::", 1)[-1] == asset_url)


def effective_evidence_present(content, srcinfo, asset_url, checksum):
    """Evidence must be an effective source/checksum entry, not a comment
    or substring. Used by classify_patch and by main()'s retention gate."""
    assignments = None if srcinfo else _parse_assignments(content)
    sources = [value for field in _all_field_names(content, srcinfo)
               if SOURCE_RE.match(field)
               for value in _field_values(field, content, srcinfo, assignments)]
    checksums = [value for field in _all_field_names(content, srcinfo)
                 if CHECKSUM_RE.match(field)
                 for value in _field_values(field, content, srcinfo, assignments)]
    return (any(_is_evidence_source(token, asset_url) for token in sources),
            bool(checksum) and checksum in checksums)


def _field_change_allowed(field, before, after):
    """Narrow legit transitions for fields that are otherwise gate
    territory: arch may narrow 'any' to specific arches or add a specific
    arch, never widen to 'any' or invent an arch token; epoch may be
    added as 1 or incremented by one, never jumped/removed; validpgpkeys
    may rotate to full 40-hex fingerprints without dropping keys.
    Mirror of fieldChangeAllowed() in patch-validation.mjs."""
    if field == "arch":
        known = {"x86_64", "aarch64", "armv7h", "i686", "pentium4", "riscv64"}
        return bool(after) and all(arch in known for arch in after) and \
            ("any" in before or all(arch in after for arch in before))
    if field == "epoch":
        try:
            old_epoch = int(before[0]) if before else 0
            new_epoch = int(after[0]) if len(after) == 1 else None
        except ValueError:
            return False
        return new_epoch is not None and new_epoch == old_epoch + 1
    if field == "validpgpkeys":
        return len(after) >= max(len(before), 1) and \
            all(re.fullmatch(r"[0-9A-Fa-f]{40}", key) for key in after)
    return False


def classify_patch(originals, proposed, evidence=None):
    """Deterministic diff classifier. Returns rejection reasons ([] = allow).

    originals/proposed map package-relative filename -> text (nested
    supplied files included); proposed holds only changed files. Bounded
    safe repairs (depends, pkgdesc, options, package() file placement,
    desktop/service text, arch narrowing, epoch +1, key rotation) pass;
    anything that changes root scriptlets, package relations, identity
    fields, sources beyond the verified evidence, network/exec behaviour
    anywhere in the recipe or auxiliary executable files, or setuid modes
    is rejected. No human review: the caller keeps the deterministic
    recipe instead.
    """
    evidence = evidence or {}
    reasons = []
    asset_url = evidence.get("asset_url") if isinstance(evidence.get("asset_url"), str) else ""
    checksum = evidence.get("asset_sha256") if isinstance(evidence.get("asset_sha256"), str) else ""

    for name, content in sorted(proposed.items()):
        original = originals.get(name, "")
        if content == original:
            continue
        base = name.rsplit("/", 1)[-1]
        if base.endswith(".install"):
            reasons.append(f"{name}: AI patches may not introduce or change .install scriptlets")
        executable = base in {"PKGBUILD", "install.sh"} or base.endswith(EXECUTABLE_SUFFIXES)
        for line in _introduced(original, content):
            stripped = line.strip()
            blanked = _blank_quotes(line)
            if PIPE_SHELL_RE.search(blanked) or \
                    re.search(r"(?:^\s*|[;|&]\s*)[\"']eval[\"'](?![\w-])", line):
                reasons.append(f"{name}: introduced pipe-to-shell/eval: {stripped[:80]}")
            if executable and re.search(
                    r"(?:^\s*|[;|&]\s*)(?:read|mapfile|readarray)\b[^;|&]*\b(" +
                    "|".join(FORBIDDEN_FIELDS + IDENTITY_FIELDS + TRANSITION_FIELDS) + r")\b", line):
                reasons.append(f"{name}: introduced indirect field write: {stripped[:80]}")
            if executable and re.search(
                    r"\b(?:declare|typeset|local)\s+-[A-Za-z]*n\b", line):
                reasons.append(f"{name}: introduced nameref: {stripped[:80]}")
            if SETUID_RE.search(line):
                reasons.append(f"{name}: introduced setuid/setgid/world-writable chmod: {stripped[:80]}")
            if executable and (FETCH_RE.search(blanked) or
                               (RSYNC_RE.search(blanked) and RSYNC_REMOTE_RE.search(line)) or
                               INTERPRETER_RE.search(line) or
                               (re.search(r"\b(system|popen|exec[lvp]*)\s*\(", line) and
                                re.search(r"\b(curl|wget|nc|npx)\b|https?://", line))):
                reasons.append(f"{name}: introduced network fetch: {stripped[:80]}")
            if executable and EXEC_RE.search(blanked):
                reasons.append(f"{name}: introduced exec command: {stripped[:80]}")
            if base.endswith((".service", ".desktop")) and \
                    re.match(r"(ExecStart|Exec)\s*=", stripped) and \
                    (URL_RE.search(line) or re.search(
                        r"(?:^|[\s=])(\S*/)?(sh|bash|zsh|dash|python[0-9.]*|perl|ruby|node|curl|wget|nc|npx)\b",
                        line)):
                reasons.append(f"{name}: introduced download/exec Exec line: {stripped[:80]}")

    for name in ("PKGBUILD", ".SRCINFO"):
        if name not in proposed:
            continue
        original, content = originals.get(name, ""), proposed[name]
        srcinfo = name == ".SRCINFO"
        old_assign = None if srcinfo else _parse_assignments(original)
        new_assign = None if srcinfo else _parse_assignments(content)

        def values(field, text, assignments):
            return _field_values(field, text, srcinfo, assignments)

        for field in FORBIDDEN_FIELDS + IDENTITY_FIELDS:
            if Counter(values(field, original, old_assign)) != \
                    Counter(values(field, content, new_assign)):
                reasons.append(f"{name}: AI patches may not introduce or change {field}=")
        for field in TRANSITION_FIELDS:
            before = values(field, original, old_assign)
            after = values(field, content, new_assign)
            if Counter(before) != Counter(after) and \
                    not _field_change_allowed(field, before, after):
                reasons.append(f"{name}: AI patches may not introduce or change {field}=")
        # url= host is identity: same-host path edits pass, a new host (or
        # an obfuscated one) does not.
        old_urls = values("url", original, old_assign)
        new_urls = values("url", content, new_assign)
        if Counter(old_urls) != Counter(new_urls):
            old_hosts = {_host_of(url) for url in old_urls}
            new_hosts = {_host_of(url) for url in new_urls}
            if new_hosts != old_hosts or "" in new_hosts:
                reasons.append(f"{name}: AI patches may not change the url= host")
        # Sources incl. arch-specific source_x86_64 etc.: any added
        # effective token must be exactly the verified evidence asset.
        fields = _all_field_names(original, srcinfo) | _all_field_names(content, srcinfo)
        for field in sorted(f for f in fields if SOURCE_RE.match(f)):
            added = Counter(values(field, content, new_assign)) - \
                Counter(values(field, original, old_assign))
            for token in sorted(added):
                if not _is_evidence_source(token, asset_url):
                    reasons.append(
                        f"{name}: extra source beyond verified evidence: {token[:80]}")
        # URLs anywhere in code (comments excluded) must be evidence or
        # pre-existing; constructed/obfuscated URLs are caught via the
        # effective source/url comparisons above.
        old_code = "\n".join(_code_lines(original))
        new_code = "\n".join(_code_lines(content))
        same_host_url = {url for url in new_urls
                         if _host_of(url) and _host_of(url) in {_host_of(u) for u in old_urls}}
        for url in sorted(set(URL_RE.findall(new_code)) - set(URL_RE.findall(old_code))):
            if url != asset_url and url not in same_host_url:
                reasons.append(f"{name}: extra source URL beyond verified evidence: {url[:80]}")
        # Checksums incl. arch-specific: added entries must be the
        # verified checksum, SKIP never, and integrity may not shrink.
        for field in sorted(f for f in fields if CHECKSUM_RE.match(f)):
            before = Counter(values(field, original, old_assign))
            after = Counter(values(field, content, new_assign))
            for token in sorted(after - before):
                if token == "SKIP":
                    reasons.append(f"{name}: SKIP checksum introduced in {field}=")
                elif token != checksum:
                    reasons.append(f"{name}: unverified {field} entry introduced: {token[:80]}")
            if sum(after.values()) < sum(before.values()):
                reasons.append(f"{name}: checksum entries removed from {field}=")
        # Evidence retention in effective entries, not comments/substrings.
        if asset_url or checksum:
            has_source, has_checksum = effective_evidence_present(
                content, srcinfo, asset_url, checksum)
            if asset_url and not has_source:
                reasons.append(f"{name}: verified evidence URL is not an effective source entry")
            if checksum and not has_checksum:
                reasons.append(f"{name}: verified evidence SHA-256 is not an effective checksum entry")
        if not srcinfo:
            # Scriptlet functions: name+body set may not change at all.
            def scriptlets(text):
                found = {}
                for fn, start, end in _function_ranges(text):
                    if re.fullmatch(r"(pre|post)_(install|upgrade|remove)", fn):
                        found[fn] = re.sub(r"\s+", " ", text[start:end]).strip()
                return found
            if scriptlets(original) != scriptlets(content):
                reasons.append(
                    f"{name}: AI patches may not introduce or change install scriptlet functions")
            # Top level executes on source: introduced top-level lines may
            # only be assignments (incl. array continuations) or a pure
            # conditional-arch guard around assignments, never commands
            # or command substitution.
            old_top = Counter(line.strip() for line in _top_level_lines(original)
                              if line.strip())
            open_array = False
            for line in _top_level_lines(content):
                stripped = line.strip()
                if not stripped:
                    continue
                was_open = open_array
                blanked = _blank_quotes(line)
                if blanked.count("(") > blanked.count(")"):
                    open_array = True
                elif blanked.count(")") > blanked.count("("):
                    open_array = False
                if old_top[stripped]:
                    old_top[stripped] -= 1
                    continue
                if was_open or stripped in {")", "}", "fi", "done", "esac",
                                            "then", "else", ";;"}:
                    continue
                # Conditional arch deps are idiomatic PKGBUILD:
                #   if [[ $CARCH == x86_64 ]]; then depends+=(...); fi
                # Only a pure [ ]/[[ ]]/test guard (no substitution, pipes
                # or redirection) may be introduced at top level; the
                # assignments it guards still go through the path below.
                if re.match(r"(?:if|elif)\s+(?:\[\[[^\]]*\]\]|\[[^\]]*\]|"
                            r"test\s+[^;&|<>`]+)\s*(?:;\s*then)?$", stripped) and \
                        "$(" not in line and "`" not in line:
                    continue
                if re.match(r"case\s+\$\{?[A-Za-z_][A-Za-z0-9_]*\}?\s+in$", stripped):
                    continue
                if re.match(r"[A-Za-z0-9_|*+\-]+\s*\)$", stripped):
                    continue  # case label
                if re.match(r"(?:function\s+)?[A-Za-z_][A-Za-z0-9_]*\s*(?:\(\s*\))?\s*\{?$",
                            stripped):
                    continue  # function definition header
                # Leading indent is normal inside a top-level if/case guard.
                if re.match(r"\s*(?:(?:declare|typeset|local|export|readonly)\s+"
                            r"(?:-[A-Za-z]+\s+)*)?[A-Za-z_][A-Za-z0-9_]*"
                            r"(\[[^\]]*\])?\s*\+?=", line):
                    if "$(" in line or "`" in line:
                        reasons.append(
                            f"{name}: introduced top-level command substitution: {stripped[:80]}")
                    # `depends=('x'); rm …` — every ;-segment must assign.
                    for segment in _blank_quotes(line).split(";")[1:]:
                        segment = segment.strip()
                        if segment and not ASSIGN_RE.match(segment) and \
                                not re.fullmatch(r"[)\]}]+", segment):
                            reasons.append(
                                f"{name}: introduced top-level command outside "
                                f"functions: {stripped[:80]}")
                            break
                    continue
                reasons.append(
                    f"{name}: introduced top-level command outside functions: {stripped[:80]}")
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
        # Nested supplied support files (patches/fix.patch) are patchable;
        # package.toml is input-only at any depth and never a change
        # target. Mirror of validateOutput() in patch-validation.mjs,
        # where "supplied" is the input file list; here it is an existing
        # regular file under the package folder (checked below).
        if path.parts[:2] != ("packages", pkgbase) or not 3 <= len(path.parts) <= 8 \
                or change["path"] != "/".join(path.parts) \
                or any(not re.fullmatch(r"[A-Za-z0-9@._+-]+", part)
                       or part in {".", "..", ".git", ".github"}
                       for part in path.parts[2:]):
            raise SystemExit(f"patch path is outside the package allowlist: {path}")
        if path.name == "package.toml":
            raise SystemExit("AI cannot edit repository release-tracking metadata")
        if not allowed(path.name):
            raise SystemExit(f"patch path is outside the package allowlist: {path}")
        rel = "/".join(path.parts[2:])
        data = change["content"].encode("utf-8")
        total += len(data)
        if len(data) > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES or rel in seen:
            raise SystemExit("patch exceeds size limits or repeats a file")
        if b"\x00" in data:
            raise SystemExit("patch contains a NUL byte")
        target = ROOT / path
        cursor = folder
        for part in path.parts[2:]:
            cursor = cursor / part
            if cursor.is_symlink():
                raise SystemExit(f"patch may only replace an existing regular file: {path}")
        if not target.is_file():
            raise SystemExit(f"patch may only replace an existing regular file: {path}")
        seen.add(rel)
        pending.append((target, data, rel))

    originals = {}
    for target, _data, rel in pending:
        originals[rel] = target.read_text(encoding="utf-8", errors="replace")
    for name in ("PKGBUILD", ".SRCINFO"):
        originals.setdefault(name, (folder / name).read_text(encoding="utf-8", errors="replace"))
    evidence = None
    if evidence_path:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    proposed = {rel: data.decode("utf-8", errors="replace") for _target, data, rel in pending}
    rejections = classify_patch(originals, proposed, evidence)
    if rejections:
        raise SystemExit("deterministic diff classifier rejected the AI patch: "
                         + "; ".join(rejections))

    staged = {name: (folder / name).read_bytes() for name in ("PKGBUILD", ".SRCINFO", "package.toml")}
    staged.update({rel: data for _target, data, rel in pending})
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
        # Effective source/checksum entries only: a comment or substring
        # mentioning the evidence does not retain it.
        if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum) or \
                not effective_evidence_present(pkgbuild, False, asset_url, checksum)[1] or \
                not effective_evidence_present(srcinfo, True, asset_url, checksum)[1]:
            raise SystemExit("PKGBUILD and .SRCINFO must retain the verified upstream SHA-256 as an effective checksum entry")
        if not isinstance(asset_url, str) or \
                not effective_evidence_present(pkgbuild, False, asset_url, checksum)[0] or \
                not effective_evidence_present(srcinfo, True, asset_url, checksum)[0]:
            raise SystemExit("PKGBUILD and .SRCINFO must retain the exact verified upstream asset URL as an effective source entry")
    for target, data, _rel in pending:
        target.write_bytes(data)
    write_rationale(pkgbase, "AI review" if review else "AI repair", recorded_reasoning)
    print(response.get("summary", "Candidate package files prepared."))


if __name__ == "__main__":
    main()
