"""Small, exact edits to a PKGBUILD and its .SRCINFO.

Extracted so the repair path (`repair-build-failure.py`) and the refresh path
(`sync-aur.py` re-applying recorded repairs) change recipes the same way, byte
for byte.

Array edits parse the *effective* bash value: every `field=(...)` /
`field+=(...)` assignment (single-line, multiline, or comment-terminated) is
found, the last plain assignment wins, and the new token is inserted into the
last assignment.  The result is re-parsed and verified before returning, so
`changed=True` means the effective value really gained the token — a second
array inserted before a multiline one used to report success while bash
overrode it.  Values are allowlisted here, not just by callers: this module
interpolates into a recipe makepkg will execute.
"""
import re

OPTIONS_LINE = re.compile(r"(?m)^options=\((.*)\)[ \t]*$")
MAKEDEPENDS_LINE = re.compile(r"(?m)^makedepends=\((.*)\)[ \t]*$")
ARCH_LINE = re.compile(r"(?m)^arch=\([^\n]*\)[ \t]*(?:#.*)?\r?$")
PKGREL_LINE = re.compile(r"(?m)^pkgrel=[^\n]*$")

_OPTION_VALUE = re.compile(r"!?[A-Za-z0-9][A-Za-z0-9._+-]*")
_PACKAGE_VALUE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9@._+-]*(?:(?:>=|<=|=|>|<)[A-Za-z0-9][A-Za-z0-9._+:-]*)?")
_TEST_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.py")


def _bare(item):
    item = item.strip()
    if len(item) >= 2 and item[0] == item[-1] and item[0] in "'\"":
        return item[1:-1]
    return item


def _array_assignments(text, field):
    """All (append, body_start, body_end) for top-level `field=(...)` arrays.

    body_end is the index of the matching close paren.  Quotes and comments
    are honoured so a `)` inside a quoted token or comment does not end the
    array early.
    """
    found = []
    for match in re.finditer(rf"(?m)^{re.escape(field)}(\+?=)\(", text):
        start = match.end()
        depth, quote, index = 1, None, start
        while index < len(text) and depth:
            char = text[index]
            if quote:
                if char == quote and text[index - 1] != "\\":
                    quote = None
            elif char in "'\"":
                quote = char
            elif char == "#" and (index == start or text[index - 1] in " \t\n("):
                newline = text.find("\n", index)
                index = len(text) if newline < 0 else newline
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
        found.append((match.group(1) == "+=", start, index))
    return found


def _array_token_spans(body, offset=0):
    """(token, start, end) per token; start/end bound the unquoted token."""
    tokens, index = [], 0
    while index < len(body):
        char = body[index]
        if char in " \t\r\n":
            index += 1
        elif char == "#":
            newline = body.find("\n", index)
            index = len(body) if newline < 0 else newline + 1
        elif char in "'\"":
            end = body.find(char, index + 1)
            if end < 0:
                raise ValueError("unterminated quote in PKGBUILD array")
            tokens.append((body[index + 1:end], offset + index + 1, offset + end))
            index = end + 1
        else:
            end = index
            while end < len(body) and body[end] not in " \t\r\n#":
                end += 1
            tokens.append((body[index:end], offset + index, offset + end))
            index = end
    return tokens


def _array_tokens(body):
    return [token for token, _, _ in _array_token_spans(body)]


def bare_package_name(token):
    """`python-setuptools>=68` provides `python-setuptools`."""
    return re.split(r"[<>=]", token.strip(), maxsplit=1)[0]


def _effective_token_spans(text, field):
    values = []
    for append, start, end in _array_assignments(text, field):
        tokens = _array_token_spans(text[start:end], start)
        values = values + tokens if append else tokens
    return values


def replace_array_token(text, field, index, value):
    """Replace the effective array token at `index`, preserving formatting."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+:/-]*", value):
        raise ValueError(f"unsafe {field} token: {value!r}")
    spans = _effective_token_spans(text, field)
    if not 0 <= index < len(spans):
        raise ValueError(f"{field} has no entry {index} to replace")
    _, start, end = spans[index]
    return text[:start] + value + text[end:]


def effective_array(text, field):
    """The bash-effective value of a top-level array (last `=` wins)."""
    values = []
    for append, start, end in _array_assignments(text, field):
        tokens = _array_tokens(text[start:end])
        values = values + tokens if append else tokens
    return values


def _add_to_array(pkgbuild, field, value):
    assignments = _array_assignments(pkgbuild, field)
    effective = effective_array(pkgbuild, field)
    if value in effective:
        return pkgbuild, False
    # A versioned entry (python-setuptools>=68) already provides the package.
    bare = re.split(r"[<>=]", value, maxsplit=1)[0]
    if any(re.split(r"[<>=]", token, maxsplit=1)[0] == bare for token in effective):
        return pkgbuild, False
    if assignments:
        _, _, close = assignments[-1]
        body = pkgbuild[assignments[-1][1]:close]
        if not body.strip():
            insertion = f"'{value}'"
        elif body.endswith("\n"):
            insertion = f"'{value}'\n"
        elif body.endswith((" ", "\t")):
            insertion = f"'{value}'"
        else:
            insertion = f" '{value}'"
        updated = pkgbuild[:close] + insertion + pkgbuild[close:]
    else:
        updated = None
        for anchor in (ARCH_LINE, PKGREL_LINE):
            match = anchor.search(pkgbuild)
            if match:
                updated = (pkgbuild[:match.end()] + f"\n{field}=('{value}')"
                           + pkgbuild[match.end():])
                break
        if updated is None:
            raise ValueError(
                f"PKGBUILD has no arch= or pkgrel= line to anchor a {field} array")
    if value not in effective_array(updated, field):
        raise ValueError(f"{field} edit did not take effect; refusing to report success")
    return updated, True


def add_build_option(pkgbuild, option):
    """Add an option to the PKGBUILD options array, returning (text, changed)."""
    if not isinstance(option, str) or not _OPTION_VALUE.fullmatch(option):
        raise ValueError(f"unsafe build option: {option!r}")
    return _add_to_array(pkgbuild, "options", option)


def add_makedepend(pkgbuild, package):
    """Append a build dependency, creating the array when the recipe has none."""
    if not isinstance(package, str) or not _PACKAGE_VALUE.fullmatch(package):
        raise ValueError(f"unsafe makedepend: {package!r}")
    return _add_to_array(pkgbuild, "makedepends", package)


def add_depend(pkgbuild, package):
    """Append a runtime dependency, creating the array when none exists."""
    if not isinstance(package, str) or not _PACKAGE_VALUE.fullmatch(package):
        raise ValueError(f"unsafe depend: {package!r}")
    return _add_to_array(pkgbuild, "depends", package)


def _add_srcinfo_field(srcinfo, field, value):
    pattern = re.compile(rf"(?m)^[ \t]*{field}[ \t]*=[ \t]*(\S+)[ \t]*$")
    bare = re.split(r"[<>=]", value, maxsplit=1)[0]
    matches = list(pattern.finditer(srcinfo))
    for match in matches:
        if re.split(r"[<>=]", match.group(1), maxsplit=1)[0] == bare:
            return srcinfo, False
    # Append after the last existing entry of the same field (canonical
    # grouping), else after arch=.
    anchor = matches[-1] if matches else re.search(r"(?m)^\tarch = [^\n]*$", srcinfo)
    if not anchor:
        raise ValueError(f".SRCINFO has no arch field to anchor {field}")
    updated = srcinfo[:anchor.end()] + f"\n\t{field} = {value}" + srcinfo[anchor.end():]
    if not any(re.split(r"[<>=]", m.group(1), maxsplit=1)[0] == bare
               for m in pattern.finditer(updated)):
        raise ValueError(f".SRCINFO {field} edit did not take effect")
    return updated, True


def add_srcinfo_makedepend(srcinfo, package):
    if not isinstance(package, str) or not _PACKAGE_VALUE.fullmatch(package):
        raise ValueError(f"unsafe makedepend: {package!r}")
    return _add_srcinfo_field(srcinfo, "makedepends", package)


def add_srcinfo_depend(srcinfo, package):
    if not isinstance(package, str) or not _PACKAGE_VALUE.fullmatch(package):
        raise ValueError(f"unsafe depend: {package!r}")
    return _add_srcinfo_field(srcinfo, "depends", package)


def add_srcinfo_option(srcinfo, option):
    """Keep .SRCINFO in step with the PKGBUILD options array."""
    if not isinstance(option, str) or not _OPTION_VALUE.fullmatch(option):
        raise ValueError(f"unsafe build option: {option!r}")
    return _add_srcinfo_field(srcinfo, "options", option)


def _check_body(pkgbuild):
    """(start, end) of the check() function body, or None."""
    match = re.search(r"(?m)^check\s*\(\)\s*\{", pkgbuild)
    if not match:
        return None
    depth, index = 1, match.end()
    while index < len(pkgbuild) and depth:
        if pkgbuild[index] == "{":
            depth += 1
        elif pkgbuild[index] == "}":
            depth -= 1
        index += 1
    return match.end(), index - 1


def _pytest_invocation_lines(pkgbuild):
    """Line spans inside check() that actually invoke pytest."""
    body = _check_body(pkgbuild)
    if body is None:
        return []
    start, end = body
    lines, offset = [], start
    for line in pkgbuild[start:end].splitlines(keepends=True):
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and re.search(
                r"(?:^|[;&|]\s*|\s)(?:python3?\s+-m\s+)?pytest(?:\s|$)", line):
            lines.append((offset, offset + len(line.rstrip("\r\n")), line))
        offset += len(line)
    return lines


def add_pytest_ignore(pkgbuild, test_file):
    """Ignore one test file in check(): its imports are not packaged.

    Benchmark/comparison tests often import a rival library that no Arch
    or AUR package provides; ignoring that one file keeps the real test
    suite running instead of disabling check() entirely.  Only a real
    invocation inside check() counts: a flag mentioned in a comment is
    neither "already applied" nor a place to append.
    """
    if not isinstance(test_file, str) or not _TEST_FILE.fullmatch(test_file) \
            or ".." in test_file:
        raise ValueError(f"unsafe pytest ignore target: {test_file!r}")
    flag = f"--ignore=tests/{test_file}"
    for _, _, line in _pytest_invocation_lines(pkgbuild):
        if flag in line:
            return pkgbuild, False
    body = _check_body(pkgbuild)
    match = re.search(r"(?m)^(\s*)(?:local\s+)?pytest_options=\(\n", pkgbuild)
    if match and body and body[0] < match.start() < body[1]:
        if flag in pkgbuild[match.start():body[1]]:
            return pkgbuild, False
        indent = match.group(1) + "  "
        updated = pkgbuild[:match.end()] + f"{indent}{flag}\n" + pkgbuild[match.end():]
        if flag not in updated:
            raise ValueError("pytest ignore edit did not take effect")
        return updated, True
    for start, end, line in _pytest_invocation_lines(pkgbuild):
        # Appending after a continuation, `||`, `;`, or a pipe would hand
        # the flag to the wrong command or break the line; only a plain
        # single-command invocation is edited deterministically.
        if line.rstrip().endswith("\\") or any(op in line for op in ("||", ";", "|", "&&")):
            continue
        updated = pkgbuild[:end] + f" {flag}" + pkgbuild[end:]
        if not any(flag in text for _, _, text in _pytest_invocation_lines(updated)):
            raise ValueError("pytest ignore edit did not take effect")
        return updated, True
    raise ValueError("PKGBUILD has no plain pytest invocation in check() "
                     "to add an ignore flag to")


_PKGREL_VALUE = re.compile(r"(?m)^pkgrel=(['\"]?)(\d+(?:\.\d+)?)\1[ \t]*(?:#.*)?$")
_SRCINFO_PKGREL = re.compile(r"(?m)^([ \t]*pkgrel[ \t]*=[ \t]*)(\d+(?:\.\d+)?)[ \t]*$")


def bump_pkgrel(pkgbuild, srcinfo):
    """Increment pkgrel in PKGBUILD and .SRCINFO; return (both, old, new).

    A recipe this repository changed on top of upstream must not publish
    under upstream's exact pkgver-pkgrel: pacman would see the same
    version with different content.  Decimal pkgrels (1.1) bump their
    last component (1.2), staying above upstream and below the next
    integer upstream may choose.
    """
    match = _PKGREL_VALUE.search(pkgbuild)
    if not match:
        raise ValueError("PKGBUILD has no simple numeric pkgrel to bump")
    old = match.group(2)
    if "." in old:
        head, _, tail = old.rpartition(".")
        new = f"{head}.{int(tail) + 1}"
    else:
        new = str(int(old) + 1)
    srcinfo_match = _SRCINFO_PKGREL.search(srcinfo)
    if not srcinfo_match:
        raise ValueError(".SRCINFO has no pkgrel to bump alongside PKGBUILD")
    if srcinfo_match.group(2) != old:
        raise ValueError(
            f"pkgrel mismatch before bump: PKGBUILD {old} != .SRCINFO "
            f"{srcinfo_match.group(2)}; refusing to guess")
    pkgbuild = pkgbuild[:match.start(2)] + new + pkgbuild[match.end(2):]
    srcinfo = srcinfo[:srcinfo_match.start(2)] + new + srcinfo[srcinfo_match.end(2):]
    return pkgbuild, srcinfo, old, new


def _simple_assignments(text):
    values = {}
    for match in re.finditer(r"(?m)^([A-Za-z_][A-Za-z0-9_]*)=([^\s#]+)[ \t]*(?:#.*)?$", text):
        values.setdefault(match.group(1), _bare(match.group(2)))
    return values


def _expand_variables(value, assignments):
    # One level at a time (pkgname=${_pkgname}-bin, _pkgname=hiddify-desktop);
    # substring/pattern expansions (${_name:0:1}) are left untouched.
    for _ in range(8):
        expanded = re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
            lambda m: assignments.get(m.group(1) or m.group(2), m.group(0)),
            value)
        if expanded == value:
            return expanded
        value = expanded
    return value


def _source_local_name(token):
    if "::" in token:
        return token.split("::", 1)[0]
    return token.rstrip("/").rsplit("/", 1)[-1]


def set_sha256sum_for_source(pkgbuild, srcinfo, local_name, digest):
    """Point the sha256sums entry for source `local_name` at `digest`.

    Returns (pkgbuild, srcinfo, matched, changed).  The entry is found by
    source position (expanding simple $variables in source tokens), so a
    second entry for a local .install file is updated without touching
    the upstream tarball's sum.  `matched` is False when the recipe does
    not list the file as a source at all; a PKGBUILD/.SRCINFO disagreement
    about the entry is an error, never a silent half-update.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", digest or ""):
        raise ValueError(f"unsafe sha256 digest: {digest!r}")
    assignments = _simple_assignments(pkgbuild)
    sources = [_expand_variables(token, assignments)
               for token in effective_array(pkgbuild, "source")]
    indexes = [i for i, token in enumerate(sources)
               if _source_local_name(token) == local_name]
    if not indexes:
        return pkgbuild, srcinfo, False, False
    if len(indexes) > 1:
        raise ValueError(f"source lists {local_name} more than once; refusing to guess")
    index = indexes[0]
    sums = effective_array(pkgbuild, "sha256sums")
    if index >= len(sums):
        raise ValueError(
            f"sha256sums has {len(sums)} entries for {len(sources)} sources; "
            f"no entry for {local_name}")
    changed = False
    if sums[index].lower() != digest:
        pkgbuild = replace_array_token(pkgbuild, "sha256sums", index, digest)
        changed = True
    srcinfo_sources = re.findall(r"(?m)^[ \t]*source[ \t]*=[ \t]*(\S+)[ \t]*$", srcinfo)
    srcinfo_indexes = [i for i, token in enumerate(srcinfo_sources)
                       if _source_local_name(token) == local_name]
    if srcinfo_indexes != [index]:
        raise ValueError(
            f".SRCINFO source entries do not line up with PKGBUILD for {local_name}")
    sha_lines = list(re.finditer(
        r"(?m)^([ \t]*sha256sums[ \t]*=[ \t]*)(\S+)[ \t]*$", srcinfo))
    if index >= len(sha_lines):
        raise ValueError(f".SRCINFO has no sha256sums entry for {local_name}")
    line = sha_lines[index]
    if line.group(2).lower() != digest:
        srcinfo = srcinfo[:line.start(2)] + digest + srcinfo[line.end(2):]
        changed = True
    return pkgbuild, srcinfo, True, changed
