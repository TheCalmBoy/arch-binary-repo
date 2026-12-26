"""Deterministic provenance for catalogued packages.

The build method is a property of the recipe, never of the package name
or of what ``package.toml`` declares: a recipe that defines build/check/
pkgver functions, carries compiler/build-system makedepends, or compiles
inside prepare()/package() is built here; everything else repackages an
upstream artifact.  Declared provenance is cross-checked against the
recipe and the acquisition method, never validated against itself.

This module also owns the small, non-executing PKGBUILD assignment parser
shared by catalog.py (PKGBUILD vs .SRCINFO identity) and
request-ai-package-review.py (effective source/checksum preservation).
It understands quoting, comments, heredocs, arrays, ``+=``, arch-suffixed
fields and ``$var``/``${var...}`` expansion of previously assigned
variables.  Anything it cannot expand deterministically (command
substitution, arithmetic, pattern replacement, ...) is reported as
unknown so callers fail closed instead of guessing.
"""
import fnmatch
import re

BUILD_METHODS = ("upstream_binary", "source_build")
SOURCE_ORIGINS = ("github_release", "aur", "git", "local", "unknown")
ACQUISITION_METHOD = {
    "upstream-binary": ("upstream_binary", "github_release"),
    "aur-recipe": (None, "aur"),
    "aur-binary": ("upstream_binary", "aur"),
    "aur-source": ("source_build", "aur"),
    "github-source": ("source_build", "github_release"),
    "custom": (None, "unknown"),
}
BUILD_FUNCTIONS = ("build", "check", "pkgver")
PREPARE_FUNCTION = "prepare"
# Kept for import compatibility; the -bin test itself is now done on the
# parsed, expanded pkgname values, never on raw recipe text (a comment or
# a ``foo-bin-extra`` name must not unlock the repack prepare() path).
DECLARED_REPACK = re.compile(r"(?m)^pkgname=.*-bin\b")
NAME = re.compile(r"^(?![a-z0-9@._+-]*\.\.)[a-z0-9][a-z0-9@._+-]*$")

# Makedepends that compile or drive a build system.  Extraction/repack
# tools (binutils, libarchive, patchelf, unzip, squashfs-tools, and
# nodejs for asar/electron repacking) are deliberately absent: an
# extract-only -bin recipe legitimately needs them and stays an
# upstream_binary.
COMPILER_MAKEDEPENDS = frozenset({
    "autoconf", "automake", "base-devel", "bazel", "buck2", "cabal-install",
    "cargo", "ccache", "clang", "cmake", "crystal", "dotnet-sdk", "dune",
    "gcc", "gcc-fortran", "ghc", "go", "golang", "gradle", "groovy",
    "jdk-openjdk", "jre-openjdk", "kotlin", "libtool", "llvm", "make",
    "maven", "meson", "nim", "ninja", "npm", "ocaml", "pnpm",
    "python-build", "python-flit-core", "python-hatchling",
    "python-maturin", "python-poetry", "python-poetry-core",
    "python-setuptools", "python-wheel", "qmake", "qt6-tools", "rust",
    "rustup", "sbt", "scala", "stack", "vala", "yarn", "zig",
})
# Compile commands, matched at command position inside a function body
# with quoted strings blanked, so ``echo "cargo build"`` does not count.
COMPILE_COMMAND = re.compile(
    r"(?:^|[;\n]|&&|\|\||\|)\s*(?:sudo\s+|env\s+(?:\S+=\S+\s+)*)?"
    r"(?:cargo\s+(?:build|install)|go\s+(?:build|install)|"
    r"cmake\b|meson\s+(?:setup|compile|install)|ninja\b|make\b|gmake\b|"
    r"gcc\b|g\+\+\b|cc\b|c\+\+\b|clang\b|rustc\b|javac\b|"
    r"npm\s+(?:run|ci|install)|yarn\s+(?:build|install)|pnpm\s+(?:build|install)|"
    r"python3?\s+-m\s+(?:build|pip\s+wheel)|pip3?\s+wheel|"
    r"\./configure\b|autoreconf\b|qmake\d?\b|dotnet\s+(?:build|publish)|"
    r"mvn\b|gradle\b|zig\s+build|dune\s+build|cabal\s+build|stack\s+build|"
    r"mix\s+compile|rebar3\s+compile|swift\s+build|xcodebuild\b)",
    re.MULTILINE)
FUNCTION_DEF = re.compile(
    r"(?m)^[ \t]*(?:function[ \t]+)?([A-Za-z_][A-Za-z0-9_-]*)"
    r"[ \t]*(?:\(\s*\))?[ \t]*(?:\n[ \t]*)?\{")
_SHELL_KEYWORDS = frozenset({
    "if", "then", "else", "elif", "fi", "for", "while", "until", "do",
    "done", "case", "esac", "select", "time", "coproc", "in",
})
MAKEPKG_VARS = frozenset({
    "srcdir", "pkgdir", "startdir", "CARCH", "CHOST", "MAKEFLAGS",
    "CPPFLAGS", "CFLAGS", "CXXFLAGS", "LDFLAGS", "RUSTFLAGS",
})


class UnknownExpansion(ValueError):
    """A PKGBUILD word cannot be expanded without executing the recipe."""


def _require_text(pkgbuild):
    if not isinstance(pkgbuild, str):
        raise ValueError(f"pkgbuild must be str, got {type(pkgbuild).__name__}")
    return pkgbuild


def strip_comment_lines(pkgbuild):
    return "\n".join(line for line in _require_text(pkgbuild).splitlines()
                     if not line.lstrip().startswith("#"))


def scrub_recipe(pkgbuild):
    """Blank comments and heredoc bodies, preserving quotes and newlines."""
    text = _require_text(pkgbuild)
    out = []
    index, length = 0, len(text)
    quote = None
    heredocs = []
    at_line_start = True
    while index < length:
        char = text[index]
        if heredocs and at_line_start:
            end = text.find("\n", index)
            line = text[index:] if end == -1 else text[index:end]
            if line.strip() == heredocs[0]:
                heredocs.pop(0)
                out.append(line)
            else:
                out.append(" " * len(line))
            if end == -1:
                break
            out.append("\n")
            index = end + 1
            continue
        if quote:
            out.append(char)
            if char == "\\" and quote == '"' and index + 1 < length:
                out.append(text[index + 1])
                index += 2
                at_line_start = False
                continue
            if char == quote:
                quote = None
            at_line_start = char == "\n"
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            out.append(char)
            at_line_start = False
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            out.append(text[index:index + 2])
            at_line_start = text[index + 1] == "\n"
            index += 2
            continue
        if char == "#" and (at_line_start or text[index - 1] in " \t;|&()"):
            end = text.find("\n", index)
            if end == -1:
                break
            out.append(" " * (end - index))
            index = end
            continue
        if text.startswith("<<", index) and not text.startswith("<<<", index):
            match = re.match(r"<<-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_-]*)\1",
                             text[index:])
            if match:
                heredocs.append(match.group(2))
                out.append(match.group(0))
                index += len(match.group(0))
                at_line_start = False
                continue
        out.append(char)
        at_line_start = char == "\n"
        index += 1
    return "".join(out)


def _blank_quoted(text):
    out, quote, index = [], None, 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote == '"' and index + 1 < len(text):
                out.append("  ")
                index += 2
                continue
            out.append(char if char == "\n" else " ")
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            out.append(" ")
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _function_spans(text):
    """(name, header_start, body_start, end) for each function definition."""
    spans = []
    for match in FUNCTION_DEF.finditer(text):
        name, header = match.group(1), match.group(0)
        if name in _SHELL_KEYWORDS:
            continue
        if "function" not in header and "(" not in header:
            continue
        depth, quote, index = 1, None, match.end()
        while index < len(text) and depth:
            char = text[index]
            if quote:
                if char == "\\" and quote == '"':
                    index += 1
                elif char == quote:
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
            index += 1
        spans.append((name, match.start(), match.end(), index))
    return spans


def recipe_functions(pkgbuild):
    """Map top-level function name -> body texts (scrubbed, unexecuted)."""
    text = scrub_recipe(pkgbuild)
    functions = {}
    for name, _start, body_start, end in _function_spans(text):
        functions.setdefault(name, []).append(text[body_start:max(end - 1, body_start)])
    return functions


def _blank_function_bodies(text):
    chars = list(text)
    for _name, start, _body, end in _function_spans(text):
        for position in range(start, min(end, len(chars))):
            if chars[position] != "\n":
                chars[position] = " "
    return "".join(chars)


def _expand_parameter(body, env):
    match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(.*)$", body, re.DOTALL)
    if not match:
        raise UnknownExpansion(f"unsupported parameter expansion ${{{body}}}")
    name, rest = match.group(1), match.group(2)
    value = env.get(name)
    if rest in ("[@]", "[*]"):
        if value is None:
            return f"<unset:{name}>"
        return "\x00".join(value) if isinstance(value, list) else value
    if rest.startswith("["):
        index = re.fullmatch(r"\[([0-9]+)\]", rest)
        if not index or not isinstance(value, list):
            raise UnknownExpansion(f"unsupported array index in ${{{body}}}")
        position = int(index.group(1))
        return value[position] if position < len(value) else ""
    scalar = None if value is None else (
        value[0] if isinstance(value, list) and value else
        "" if isinstance(value, list) else value)
    if not rest:
        return f"<unset:{name}>" if scalar is None else scalar
    if rest.startswith(":") and not re.match(r"^:[-=+?]", rest):
        parts = rest[1:].split(":")
        if len(parts) > 2 or scalar is None:
            raise UnknownExpansion(f"unsupported substring expansion ${{{body}}}")
        try:
            offset = int(parts[0].strip() or "0")
            count = int(parts[1].strip()) if len(parts) == 2 else None
        except ValueError:
            raise UnknownExpansion(f"unsupported substring expansion ${{{body}}}")
        start = offset if offset >= 0 else max(len(scalar) + offset, 0)
        return scalar[start:] if count is None else scalar[start:start + count]
    operator = re.match(r"^(:?[-=+?])(.*)$", rest, re.DOTALL)
    if operator:
        op, word = operator.group(1), operator.group(2)
        present = scalar is not None and (scalar != "" or not op.startswith(":"))
        if op.endswith("-") or op.endswith("="):
            return scalar if present else _expand_word(word, env)
        if op.endswith("+"):
            return _expand_word(word, env) if present else ""
        if present:
            return scalar
        raise UnknownExpansion(f"required variable {name} is unset")
    replace = re.match(r"^(//|/|/#|/%)(.*)$", rest, re.DOTALL)
    if replace and scalar is not None:
        # ${var/pat/repl}, ${var//pat/repl}, anchored /# and /%:
        # routine in pkgver=${_ver//-/.}.  Pattern is a glob.
        op, body = replace.groups()
        parts, current, index = [], [], 0
        while index < len(body) and len(parts) < 1:
            char = body[index]
            if char == "\\" and index + 1 < len(body):
                current.append(body[index:index + 2])
                index += 2
            elif char == "/":
                parts.append("".join(current))
                current = []
                index += 1
            else:
                current.append(char)
                index += 1
        parts.append("".join(current) + body[index:])
        pattern = _expand_word(parts[0], env)
        replacement = _expand_word(parts[1], env) if len(parts) > 1 else ""
        regex = fnmatch.translate(pattern)
        # fnmatch anchors the whole string; strip anchors for search.
        regex = regex.removeprefix("(?s:").removesuffix(")\\Z")
        if op == "/#":
            regex = "\\A(?:" + regex + ")"
        elif op == "/%":
            regex = "(?:" + regex + ")\\Z"
        return re.sub(regex, lambda _m: replacement, scalar,
                      count=0 if op == "//" else 1)
    trim = re.match(r"^(#{1,2}|%{1,2})(.*)$", rest, re.DOTALL)
    if trim and scalar is not None:
        pattern = _expand_word(trim.group(2), env)
        longest = len(trim.group(1)) == 2
        candidates = range(len(scalar) + 1)
        if trim.group(1).startswith("#"):
            hits = [i for i in candidates if fnmatch.fnmatchcase(scalar[:i], pattern)]
            return scalar[(max(hits) if longest else min(hits)):] if hits else scalar
        hits = [i for i in candidates if fnmatch.fnmatchcase(scalar[i:], pattern)]
        return scalar[:(min(hits) if longest else max(hits))] if hits else scalar
    raise UnknownExpansion(f"unsupported parameter expansion ${{{body}}}")


def _expand_word(word, env):
    out, index = [], 0
    while index < len(word):
        char = word[index]
        if char == "'":
            end = word.find("'", index + 1)
            if end == -1:
                raise UnknownExpansion("unterminated single quote")
            out.append(word[index + 1:end])
            index = end + 1
        elif char == '"':
            end, inner = index + 1, []
            while end < len(word) and word[end] != '"':
                if word[end] == "\\" and end + 1 < len(word) and word[end + 1] in '$`"\\\n':
                    if word[end + 1] != "\n":
                        inner.append(word[end:end + 2])
                    end += 2
                else:
                    inner.append(word[end])
                    end += 1
            if end >= len(word):
                raise UnknownExpansion("unterminated double quote")
            out.append(_expand_unquoted("".join(inner), env, quoted=True))
            index = end + 1
        elif char == "\\":
            if index + 1 < len(word):
                if word[index + 1] != "\n":
                    out.append(word[index + 1])
                index += 2
            else:
                index += 1
        else:
            end = index
            while end < len(word) and word[end] not in "'\"\\":
                end += 1
            out.append(_expand_unquoted(word[index:end], env, quoted=False))
            index = end
    return "".join(out)


def _expand_unquoted(segment, env, quoted):
    out, index = [], 0
    while index < len(segment):
        char = segment[index]
        if char == "\\" and index + 1 < len(segment):
            nxt = segment[index + 1]
            out.append(segment[index:index + 2] if quoted and nxt not in '$`"\\' else nxt)
            index += 2
            continue
        if char == "`" or segment.startswith("$(", index):
            raise UnknownExpansion("command/arithmetic substitution is not expandable")
        if char == "$":
            if segment.startswith("${", index):
                depth, end = 1, index + 2
                while end < len(segment) and depth:
                    if segment.startswith("${", end):
                        depth += 1
                        end += 1
                    elif segment[end] == "}":
                        depth -= 1
                    end += 1
                if depth:
                    raise UnknownExpansion("unterminated parameter expansion")
                out.append(_expand_parameter(segment[index + 2:end - 1], env))
                index = end
                continue
            match = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)", segment[index:])
            if match:
                name = match.group(1)
                value = env.get(name)
                if value is None:
                    out.append(f"<unset:{name}>")
                elif isinstance(value, list):
                    out.append(value[0] if value else "")
                else:
                    out.append(value)
                index += len(match.group(0))
                continue
            if index + 1 < len(segment) and segment[index + 1] in "@*#?$!-_0123456789":
                raise UnknownExpansion("special parameter is not expandable")
            out.append("$")
            index += 1
            continue
        if char == "~" and index == 0 and not quoted:
            raise UnknownExpansion("tilde expansion is not expandable")
        out.append(char)
        index += 1
    return "".join(out)


def _split_words(text):
    words, current, quote, depth, index = [], [], None, 0, 0
    while index < len(text):
        char = text[index]
        if quote:
            current.append(char)
            if char == "\\" and quote == '"' and index + 1 < len(text):
                current.append(text[index + 1])
                index += 1
            elif char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
            current.append(char)
        elif char == "\\" and index + 1 < len(text):
            current.append(text[index:index + 2])
            index += 1
        elif text.startswith("$(", index) or text.startswith("${", index):
            depth += 1
            current.append(text[index:index + 2])
            index += 1
        elif char in ")}" and depth:
            depth -= 1
            current.append(char)
        elif char.isspace() and not depth:
            if current:
                words.append("".join(current))
                current = []
        else:
            current.append(char)
        index += 1
    if current:
        words.append("".join(current))
    return words


def parse_assignments(pkgbuild):
    """Top-level assignments in order, expanded against prior assignments.

    Returns ``(assignments, env)``; each assignment has ``name``,
    ``append``, ``is_array``, ``raw``, ``values`` (expanded, or None when
    unexpandable), ``error`` and ``references``.  Function bodies never
    contribute: identity/source fields are global in makepkg.
    """
    text = _blank_function_bodies(scrub_recipe(pkgbuild))
    env = {name: f"<makepkg:{name}>" for name in MAKEPKG_VARS}
    assignments = []
    lines, buffer, depth, quote = [], "", 0, None
    for physical in text.splitlines():
        buffer = f"{buffer}\n{physical}" if buffer else physical
        for char in physical:
            if quote:
                if char == quote:
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth = max(depth - 1, 0)
        if depth or quote or buffer.rstrip().endswith("\\"):
            continue
        lines.append(buffer)
        buffer = ""
    if buffer:
        lines.append(buffer)
    assignment_re = re.compile(
        r"^[ \t]*(?:(?:export|declare|local|readonly|typeset)[ \t]+"
        r"(?:-[A-Za-z]+[ \t]+)*)?([A-Za-z_][A-Za-z0-9_]*)(\+?=)(.*)$",
        re.DOTALL)
    # case $CARCH in x86_64) source=(...) ;; esac is the standard
    # multi-arch shape: assignments in a branch are the arch-suffixed
    # fields (source_x86_64) .SRCINFO carries, not a bare source that
    # last-branch-wins would mangle.
    annotated, in_carch_case, case_arch = [], False, None
    for line in lines:
        stripped = line.strip()
        if re.match(r"case\s+\$\{?CARCH\}?\s+in\b", stripped):
            in_carch_case, case_arch = True, None
            continue
        if in_carch_case and stripped == "esac":
            in_carch_case, case_arch = False, None
            continue
        if in_carch_case:
            branch = re.match(r"^([A-Za-z0-9_|*]+)\)\s*(.*)$",
                              stripped, re.DOTALL)
            if branch:
                tokens = [tok for tok in branch.group(1).split("|")
                          if tok != "*"]
                case_arch = tokens[0] if tokens else None
                line = branch.group(2)
                if not line.strip():
                    continue
        annotated.append((line, case_arch if in_carch_case else None))
        if in_carch_case and ";;" in line:
            case_arch = None
    for line, arch_suffix in annotated:
        segments, current, seg_quote, seg_depth, index = [], [], None, 0, 0
        while index < len(line):
            char = line[index]
            if seg_quote:
                current.append(char)
                if char == seg_quote:
                    seg_quote = None
                index += 1
                continue
            if char in ("'", '"'):
                seg_quote = char
                current.append(char)
                index += 1
                continue
            if char == "(":
                seg_depth += 1
            elif char == ")":
                seg_depth = max(seg_depth - 1, 0)
            if not seg_depth and (char == ";" or line.startswith("&&", index)
                                  or line.startswith("||", index)):
                segments.append("".join(current))
                current = []
                index += 1 if char == ";" else 2
                continue
            current.append(char)
            index += 1
        segments.append("".join(current))
        for segment in segments:
            match = assignment_re.match(segment.strip("\n"))
            if not match:
                continue
            name, operator, rhs = match.group(1), match.group(2), match.group(3).strip()
            if arch_suffix and not name.endswith(f"_{arch_suffix}"):
                name = f"{name}_{arch_suffix}"
            append = operator == "+="
            is_array = rhs.startswith("(")
            transient = False
            if is_array:
                close = rhs.rfind(")")
                if close == -1:
                    raw, transient = [], True
                else:
                    raw = _split_words(rhs[1:close])
                    transient = bool(rhs[close + 1:].strip())
            else:
                words = _split_words(rhs)
                raw = words[:1]
                transient = len(words) > 1
            references = set()
            for word in raw:
                references |= set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", word))
            values, error = None, None
            try:
                if transient:
                    raise UnknownExpansion("assignment prefixes a command")
                values = []
                for word in raw:
                    values.extend(_expand_word(word, env).split("\x00"))
            except UnknownExpansion as exc:
                error = str(exc)
            assignments.append({
                "name": name, "append": append, "is_array": is_array,
                "raw": raw, "values": values, "error": error,
                "references": references,
                "indented": bool(segment[:1] in (" ", "\t")),
            })
            if values is None:
                env[name] = None
            elif is_array:
                prior = env.get(name)
                base = prior if append and isinstance(prior, list) else []
                env[name] = base + values
            elif append:
                prior = env.get(name)
                prior_text = prior if isinstance(prior, str) else (
                    prior[0] if isinstance(prior, list) and prior else "")
                env[name] = prior_text + (values[0] if values else "")
            else:
                env[name] = values[0] if values else ""
    return assignments, env


def _scalar(env, name):
    value = env.get(name)
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _list(env, name):
    value = env.get(name)
    if value is None:
        return None
    return value if isinstance(value, list) else [value]


# Commands an extract/repack build() legitimately runs.  A build()
# doing only these is repacking an upstream artifact, not compiling;
# anything else (./build.sh, python setup.py, ...) is a source build.
REPACK_COMMANDS = frozenset({
    "ar", "asar", "awk", "basename", "bsdtar", "cabextract", "cat", "cd",
    "chmod", "chown", "chrpath", "cp", "cut", "declare", "dirname",
    "dpkg-deb", "echo", "exit", "export", "false", "find", "grep",
    "head", "install", "ln", "local", "mkdir", "mktemp", "mv", "node",
    "objcopy", "patchelf", "popd", "printf", "pushd", "pwd", "readlink",
    "readonly", "realpath", "return", "rm", "rmdir", "rpm2cpio", "sed",
    "set", "shift", "sort", "strip", "tail", "tar", "test", "touch",
    "tr", "true", "umask", "unar", "uniq", "unsquashfs", "unzip",
    "xargs", "7z", "7zz", "[", "[[",
})
TEST_COMMAND = re.compile(
    r"(?:^|[;\n]|&&|\|\||\|)\s*(?:ctest\b|pytest\b|"
    r"(?:make|gmake|ninja|meson|cargo|go)\s+(?:check|test)\b)",
    re.MULTILINE)


def _command_heads(body):
    """First word of each command in a function body (quotes blanked)."""
    heads = []
    for segment in re.split(r"[;\n]|&&|\|\||\|", _blank_quoted(body)):
        words = segment.split()
        while words and (words[0] in _SHELL_KEYWORDS
                         or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*",
                                         words[0])
                         or words[0] in ("sudo", "env", "command", "exec",
                                         "!", "time")):
            words = words[1:]
        if words:
            heads.append(words[0].rsplit("/", 1)[-1])
    return heads


def _without_destdir_install(body):
    """Drop `make DESTDIR=... install` lines: installing a prebuilt
    tree in package() is repacking, not compiling."""
    kept = []
    for line in body.splitlines():
        if re.search(r"\b(?:make|gmake)\b", line) \
                and "DESTDIR" in line \
                and re.search(r"\binstall\b", line):
            continue
        kept.append(line)
    return "\n".join(kept)


def detect_build_method(pkgbuild):
    """Classify a recipe by what it does, not by its package name.

    Routine -bin shapes stay upstream_binary: a check() that merely
    runs the upstream binary, a build() that only extracts/repacks,
    `make DESTDIR=... install` in package(), and nodejs makedepends
    for asar repacking.  Compiling anywhere, compiler makedepends,
    a pkgver() (VCS) function, a test-suite check(), or a build()
    running unrecognised commands is a source build.
    """
    text = _require_text(pkgbuild)
    functions = recipe_functions(text)
    if "pkgver" in functions:
        return "source_build"
    _, env = parse_assignments(text)
    makedepends = []
    for name in env:
        if name == "makedepends" or name.startswith("makedepends_"):
            makedepends.extend(_list(env, name) or [])
    for dependency in makedepends:
        bare = re.split(r"[<>=]", dependency, 1)[0].strip()
        if bare in COMPILER_MAKEDEPENDS or bare.startswith("jdk") \
                or bare.endswith("-jdk") or bare.endswith("-sdk"):
            return "source_build"
    for bodies in functions.values():
        for body in bodies:
            if COMPILE_COMMAND.search(
                    _blank_quoted(_without_destdir_install(body))):
                return "source_build"
    for body in functions.get("check", []):
        if TEST_COMMAND.search(_blank_quoted(body)):
            return "source_build"
    for body in functions.get("build", []):
        heads = _command_heads(_without_destdir_install(body))
        if any(head not in REPACK_COMMANDS for head in heads):
            return "source_build"
    if PREPARE_FUNCTION in functions:
        # prepare() on a genuine -bin repack extracts/patches the payload;
        # anywhere else it is part of a source build.  The -bin test uses
        # parsed pkgname values, so comments/suffix spoofs do not count.
        pkgnames = _list(env, "pkgname") or []
        if pkgnames and all(name.endswith("-bin") and NAME.fullmatch(name)
                            for name in pkgnames):
            return "upstream_binary"
        return "source_build"
    return "upstream_binary"


def detect_source_origin(acquisition, default="unknown"):
    if default not in SOURCE_ORIGINS:
        raise ValueError(f"unsupported default source_origin {default!r}")
    origin = ACQUISITION_METHOD.get(acquisition, (None, default))[1] \
        if isinstance(acquisition, str) else default
    return origin if origin in SOURCE_ORIGINS else default


def _recipe_origin(pkgbuild):
    _, env = parse_assignments(pkgbuild)
    sources = []
    for name in env:
        if name == "source" or name.startswith("source_"):
            sources.extend(_list(env, name) or [])
    if not sources:
        return "local"
    urls = [item.split("::", 1)[-1] for item in sources]
    if any(url.startswith("git+") or ".git#" in url or url.endswith(".git")
           for url in urls):
        return "git"
    if any("github.com/" in url and "/releases/download/" in url for url in urls):
        return "github_release"
    if any("aur.archlinux.org" in url for url in urls):
        return "aur"
    if all("://" not in url for url in urls):
        return "local"
    return "unknown"


def resolve_provenance(data, pkgbuild):
    """Return build_method/source_origin, cross-checking every declaration."""
    if not isinstance(data, dict):
        raise ValueError(f"package metadata must be a table, got {type(data).__name__}")
    _require_text(pkgbuild)
    acquisition = data.get("acquisition", "custom")
    if not isinstance(acquisition, str) or acquisition not in ACQUISITION_METHOD:
        raise ValueError(
            f"unsupported acquisition {acquisition!r}; expected one of "
            f"{', '.join(sorted(ACQUISITION_METHOD))}")
    declared_method = data.get("build_method")
    declared_origin = data.get("source_origin")
    if declared_method is not None and declared_method not in BUILD_METHODS:
        raise ValueError(f"unsupported build_method {declared_method!r}; expected one of {', '.join(BUILD_METHODS)}")
    if declared_origin is not None and declared_origin not in SOURCE_ORIGINS:
        raise ValueError(f"unsupported source_origin {declared_origin!r}; expected one of {', '.join(SOURCE_ORIGINS)}")
    detected = detect_build_method(pkgbuild)
    expected_method, expected_origin = ACQUISITION_METHOD[acquisition]
    if expected_method and expected_method != detected:
        raise ValueError(
            f"acquisition {acquisition!r} implies {expected_method} but the "
            f"recipe is a {detected}; build_method contradicts acquisition and recipe")
    if declared_method is not None and declared_method != detected:
        raise ValueError(
            f"build_method {declared_method!r} contradicts the recipe, "
            f"which is a {detected}")
    build_method = declared_method or expected_method or detected
    if acquisition == "custom":
        evidenced = _recipe_origin(pkgbuild)
        if declared_origin is not None and evidenced != "unknown" \
                and declared_origin != evidenced:
            raise ValueError(
                f"source_origin {declared_origin!r} contradicts the recipe "
                f"sources, which evidence {evidenced!r}")
        if declared_origin in ("github_release", "aur", "git") \
                and evidenced == "unknown":
            raise ValueError(
                f"source_origin {declared_origin!r} is not evidenced by the "
                "recipe sources; declare 'unknown' or fix the sources")
        source_origin = declared_origin or evidenced
    else:
        if declared_origin is not None and declared_origin != expected_origin:
            raise ValueError(
                f"source_origin {declared_origin!r} contradicts acquisition "
                f"{acquisition!r} ({expected_origin})")
        source_origin = declared_origin or expected_origin
    return build_method, source_origin


def enforce_naming(build_method, pkgbase):
    """-bin marks an upstream binary repack; a source build keeps its real name."""
    if build_method not in BUILD_METHODS:
        raise ValueError(f"unsupported build_method {build_method!r}")
    if not isinstance(pkgbase, str) or len(pkgbase) > 64 \
            or not NAME.fullmatch(pkgbase) or pkgbase == "-bin":
        raise ValueError(f"invalid pkgbase {pkgbase!r}")
    if build_method == "upstream_binary" and not pkgbase.endswith("-bin"):
        raise ValueError(f"{pkgbase}: upstream binary packages must end in -bin")
    # source_build may legitimately end in -bin if that is the real upstream
    # name; the AI gate rejects renaming a source build to add -bin.


def provenance_toml_lines(build_method, source_origin):
    if build_method not in BUILD_METHODS or source_origin not in SOURCE_ORIGINS:
        raise ValueError("invalid provenance")
    return [f'build_method = "{build_method}"', f'source_origin = "{source_origin}"']
