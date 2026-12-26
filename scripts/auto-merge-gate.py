"""Decide whether a bot package PR may auto-merge after its branch build.

The decision is bound to evidence: exact built head, bot author, open
non-draft PR, main base, same repository, only packages/ changed (one or many packages: the AUR
refresh PR is multi-package by design and every package in it must pass
the same per-file classifier), complete diff evidence for recipe text
(missing patches on binary/renamed/removed non-recipe files are decided
by status+filename), and
a diff denylist for recipe changes that must never land unattended
(install scriptlets, provides/conflicts/replaces/backup in every shell
spelling, epoch/pkgname changes, SKIP checksums, new or downgraded
source hosts). Anything else is held with a stated reason and an
autonomous disposition (deterministic repair/reclassification loop keeps
the PR; no human gate) that the workflow comments on the PR and issue.
"""
import json
import os
import re
import urllib.request

BOT_AUTHORS = {"github-actions[bot]", "app/github-actions"}
# Fields whose change (any spelling: =, +=, multiline element, declare/
# typeset/local/export/readonly, eval, array-index assignment, .SRCINFO
# form) holds the PR. epoch/pkgname/pkgbase are identity: they hold on
# change to an existing package, not on a brand-new package recipe.
DENY_FIELDS = ("install", "provides", "conflicts", "replaces", "backup")
IDENTITY_FIELDS = ("epoch", "pkgname", "pkgbase")
CHECKSUM_FIELD = re.compile(r"^(?:md5|sha1|sha224|sha256|sha384|sha512|b2)sums(?:_[A-Za-z0-9_]+)?$")
SOURCE_FIELD = re.compile(r"^source(?:_[A-Za-z0-9_]+)?$")
# scheme://host, incl. VCS transports; host stops at path/port/userinfo.
URL_RE = re.compile(
    r"(?P<scheme>git\+https|git\+ssh|git\+http|https|http|git|ssh|ftp|mirror)"
    r"://(?:[^/@\s'\")]+@)?(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*)"
    r"(?::[0-9]+)?(?=[/\s'\")#]|$)")
SCP_RE = re.compile(r"(?<![\w@.-])(?:[A-Za-z0-9._-]+@)(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}):")
ASSIGN_RE = re.compile(
    r"(?:^|[;\s])(?:(?:declare|typeset|local|export|readonly)\s+(?:-[A-Za-z]+\s+)*)?"
    r"(?P<field>[A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]*\])?\s*\+?=")
VAR_REF_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")
INSECURE_SCHEMES = {"http", "git+http", "git", "ftp", "git+ssh", "ssh"}
SECURE_SCHEMES = {"https", "git+https"}
HOLD_DISPOSITION = ("hold-autonomous: keep the PR open for the deterministic "
                    "repair/reclassification loop; do not merge")


def issue_from_branch(branch):
    match = re.fullmatch(r"package-intake/issue-([0-9]+)", branch or "")
    return match.group(1) if match else ""


def _strip_quotes(line):
    return re.sub(r"'[^']*'|\"[^\"]*\"", "''", line)


def _assignments(line):
    """Field names assigned on a diff content line, every shell spelling.

    Quoted strings are blanked first so pkgdesc='provides=x' does not
    count, except on eval lines where the assignment lives in the quote.
    """
    raw = line.strip()
    if raw.startswith("#"):
        return []
    if re.search(r"(?<![\w-])[\"']?eval[\"']?(?![\w-])", line):
        # "eval" "provides=('evil')": the assignment lives in quotes
        # behind a quote, so allow a quote anchor on eval lines only
        # (pkgdesc='provides=x' stays blanked on ordinary lines).
        text = line
        pattern = re.compile(
            r"(?:^|[;\s\"'])(?:(?:declare|typeset|local|export|readonly)\s+(?:-[A-Za-z]+\s+)*)?"
            r"(?P<field>[A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]*\])?\s*\+?=")
    else:
        text = _strip_quotes(line)
        pattern = ASSIGN_RE
    fields = []
    for match in pattern.finditer(text):
        # `foo=bar provides=` inside a value is still an assignment in
        # shell only at command position; ASSIGN_RE anchors on start/;/space
        # after quote-blanking, which is the conservative direction.
        fields.append(match.group("field"))
    # .SRCINFO form: `provides = pacman` (spaces around =, tab indent).
    srcinfo = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s+=\s", line)
    if srcinfo and srcinfo.group(1) not in fields:
        fields.append(srcinfo.group(1))
    return fields


def _array_open_field(line):
    """Field whose array opens on this line and does not close on it."""
    if line.strip().startswith("#"):
        return None
    text = _strip_quotes(line)
    for match in ASSIGN_RE.finditer(text):
        rest = text[match.end():]
        if rest.lstrip().startswith("(") and rest.count("(") > rest.count(")"):
            return match.group("field")
    return None


def _hosts(line):
    # SCP-style git@host:path counts even on a line that also carries a
    # URL (source=('https://…' 'git@evil.example:b.git')).
    found = [(m.group("scheme"), m.group("host").lower().rstrip("."))
             for m in URL_RE.finditer(line)]
    found += [("ssh", m.group("host").lower().rstrip("."))
              for m in SCP_RE.finditer(line)]
    return list(dict.fromkeys(found))


def _element_names(line):
    names = []
    for token in re.findall(r"'([^']*)'|\"([^\"]*)\"|([A-Za-z0-9][A-Za-z0-9@._+<>=-]*)", line):
        value = next(part for part in token if part)
        names.append(re.split(r"[<>=]", value)[0])
    return names


VCS_SOURCE_RE = re.compile(r"(?:^|[\s'\"=(])(?:[^\s'\"]*::)?(?:git|hg|svn|bzr)\+")
BINARY_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".bmp", ".webp",
                   ".pdf", ".zip", ".gz", ".xz", ".zst", ".bz2", ".7z",
                   ".deb", ".rpm", ".appimage", ".woff", ".woff2", ".ttf",
                   ".otf", ".mp3", ".mp4", ".ogg", ".wav")
# Text whose contents execute or steer the build: a missing patch here
# is missing evidence. Everything else (icons, assets, docs) is decided
# by status+filename when GitHub omits the patch.
RECIPE_TEXT = {"PKGBUILD", ".SRCINFO", "package.toml"}
EXECUTABLE_SUFFIXES = (".sh", ".patch", ".service", ".desktop", ".conf",
                       ".install", ".py", ".pl", ".rb", ".js", ".mjs")
TAG_VAR_RE = re.compile(r"^_(?:upstream_)?(?:tag|commit|rev|version)$|_(?:tag|commit)$")


def _own_names(pkgbase):
    names = {pkgbase}
    for suffix in ("-bin", "-git", "-hg", "-svn", "-bzr"):
        if pkgbase.endswith(suffix):
            names.add(pkgbase[:-len(suffix)])
    return names


def _versioned_own_exception(field, line, sign, pkgbase, patch):
    """provides/conflicts whose only change is the version suffix on the
    package's own base name (flectar-mail-bin: provides=
    ("flectar-mail=$pkgver"), so .SRCINFO rewrites the line every bump).
    Requires the opposite-sign line with the same own name in this
    file's patch, so introducing a new relation still holds."""
    if field not in {"provides", "conflicts"} or not pkgbase:
        return False
    body = line.split("=", 1)[-1] if "=" in line else line
    elements = [e for e in re.findall(
        r"'([^']*)'|\"([^\"]*)\"|([A-Za-z0-9][A-Za-z0-9@._+<>=-]*)", body)]
    values = [next(part for part in e if part) for e in elements]
    values = [v for v in values if v not in {"provides", "conflicts"}]
    if not values:
        return False
    own = _own_names(pkgbase)
    names = []
    for value in values:
        name, sep, _version = value.partition("=")
        if not sep or name not in own:
            return False
        names.append(name)
    opposite = "-" if sign == "+" else "+"
    for raw in patch.splitlines():
        if raw[:1] != opposite:
            continue
        other = raw[1:]
        if field not in _assignments(other) and "=" not in other:
            continue
        for name in names:
            if re.search(r"(?<![\w@.+-])" + re.escape(name) + r"=", other):
                return True
    return False


def classify_diff(files):
    """Return hold reasons for a PR file list. Pure."""
    reasons = []
    if not files:
        return ["the pull request changes nothing"]
    entries = []
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
            reasons.append("the pull request file list contains a malformed entry; "
                           "diff evidence is incomplete")
            continue
        entries.append(entry)
    outside = [f["filename"] for f in entries
               if not f["filename"].startswith("packages/")]
    if outside:
        reasons.append("changes files outside packages/: " + ", ".join(outside[:5]))
    bases = {f["filename"].split("/")[1] for f in entries
             if f["filename"].startswith("packages/")
             and len(f["filename"].split("/")) > 2}
    # Multi-package PRs (the AUR refresh) merge when every package's
    # files pass the per-file classifier below; there is no one-package
    # hold. pkgbase in the decision stays "" for them (the workflow
    # consumer treats "" as multi-package, no single pkgbase to verify).
    # A brand-new package: every file for its base is added. Only then do
    # identity fields and the first source host count as introduction,
    # not change. Adding one file into an existing package is a change.
    new_bases = {base for base in bases
                 if all(f.get("status") == "added" for f in entries
                        if f["filename"].startswith(f"packages/{base}/"))}

    for entry in entries:
        name = entry["filename"]
        parts = name.split("/")
        pkgbase = parts[1] if len(parts) > 2 and parts[0] == "packages" else ""
        is_new_package = pkgbase in new_bases
        status = entry.get("status")
        previous = entry.get("previous_filename")
        if previous is not None:
            if not isinstance(previous, str) or not previous.startswith("packages/"):
                reasons.append(
                    f"renames {previous!r} from outside packages/ into {name}")
            elif len(previous.split("/")) > 2 and pkgbase and previous.split("/")[1] != pkgbase:
                reasons.append(f"renames {previous} across packages into {name}")
        if status == "renamed" and not previous:
            reasons.append(f"renames a file into {name} without previous_filename evidence")
        if status == "removed" and parts[-1] in {"PKGBUILD", ".SRCINFO", "package.toml"}:
            reasons.append(f"deletes the package recipe file {name}")
        if name.endswith(".install"):
            reasons.append(f"adds or changes an install scriptlet: {name}")
        patch = entry.get("patch")
        if not isinstance(patch, str) or not patch.strip():
            # GitHub omits patch for binary files, pure renames, and
            # very large diffs. Status+filename policy: a pure rename
            # within the package, a removal, and a binary/asset file
            # carry no recipe text to verify; recipe text (PKGBUILD/
            # .SRCINFO/package.toml) and executable-ish text with no
            # patch is missing evidence and holds. A large text diff
            # of a non-executable asset (README, license) merges on
            # filename: it cannot steer the build.
            pure_rename = status == "renamed" and isinstance(previous, str) \
                and previous.startswith(f"packages/{pkgbase}/")
            if pure_rename or status == "removed" or \
                    name.lower().endswith(BINARY_SUFFIXES) or \
                    (parts[-1] not in RECIPE_TEXT
                     and not name.lower().endswith(EXECUTABLE_SUFFIXES)):
                continue
            reasons.append(f"diff evidence is missing for {name} (no patch); "
                           "the change cannot be verified deterministically")
            continue

        added_sources, removed_sources = [], []
        added_url_hosts, removed_url_hosts = set(), set()
        added_any, removed_any = [], []  # hosts on any recipe line (multiline elements)
        referenced_vars = set()   # vars interpolated into source/url lines
        source_refs, url_refs = set(), set()
        changed_vars = set()      # vars assigned on a +/- line
        changed_values = {}       # var -> added raw values (tag/commit shape)
        skip_added = skip_removed = 0
        vcs_added = vcs_removed = 0
        checksum_refs = set()     # vars interpolated into checksum lines
        open_field = None         # array field open across diff lines
        for raw_line in patch.splitlines():
            if raw_line.startswith(("+++", "---", "@@", "diff ", "index ")):
                continue
            sign = raw_line[:1]
            if sign not in "+- ":
                continue
            line = raw_line[1:]
            stripped = line.strip()
            fields = _assignments(line)
            in_array = open_field
            # Track array context from every line kind, then update.
            opened = _array_open_field(line)
            closes = ")" in _strip_quotes(line) and not opened
            if sign in "+-" and stripped and not stripped.startswith("#"):
                if re.search(r"(?:^\s*|[;|&]\s*)[\"']?eval[\"']?(?![\w-])", line) or \
                        re.search(r"(?<![\w-])eval(?![\w-])", _strip_quotes(line)):
                    reasons.append(f"changes a recipe via eval in {name}: {stripped[:80]}")
                # read/mapfile/printf -v/nameref write a variable without
                # an assignment spelling: writing a deny/identity field
                # that way, or introducing a nameref at all, holds.
                indirect_write = re.search(
                    r"(?:^\s*|[;|&]\s*)(?:read|mapfile|readarray)\b[^;|&]*"
                    r"\b(" + "|".join(DENY_FIELDS + IDENTITY_FIELDS) + r")\b", line) or \
                    re.search(r"\bprintf\s+-v\s+(" +
                              "|".join(DENY_FIELDS + IDENTITY_FIELDS) + r")\b", line) or \
                    re.search(r"\b(?:declare|typeset|local)\s+-[A-Za-z]*n\b", line)
                if indirect_write and parts[-1] in {"PKGBUILD", ".SRCINFO"}:
                    reasons.append(
                        f"changes a recipe via read/mapfile/nameref in {name}: "
                        f"{stripped[:80]}")
                for field in fields:
                    if sign == "+":
                        value = line.split("=", 1)[-1].strip().strip("'\"()")
                        changed_values.setdefault(field, []).append(value)
                for field in fields:
                    if field not in (DENY_FIELDS + IDENTITY_FIELDS) and \
                            not SOURCE_FIELD.match(field) and field != "url":
                        changed_vars.add(field)
                # Deny/identity fields, incl. +=, declare/eval, index form.
                for field in fields:
                    if field in DENY_FIELDS:
                        if _bin_exception(field, line, pkgbase, is_new_package) or \
                                _versioned_own_exception(field, line, sign, pkgbase, patch):
                            continue
                        reasons.append(
                            f"changes install/provides/conflicts/replaces/backup "
                            f"({field}=) in {name}")
                    elif field in IDENTITY_FIELDS and not is_new_package:
                        reasons.append(f"changes {field}= in {name}")
                    elif CHECKSUM_FIELD.match(field):
                        count = len(re.findall(r"(?<![\w-])SKIP(?![\w-])", line))
                        if sign == "+":
                            skip_added += count
                        else:
                            skip_removed += count
                # Multiline array element of a deny/identity/checksum array.
                if in_array and not fields:
                    if in_array in DENY_FIELDS:
                        if not _bin_exception(in_array, line, pkgbase, is_new_package) and \
                                not _versioned_own_exception(in_array, line, sign, pkgbase, patch):
                            reasons.append(
                                f"changes install/provides/conflicts/replaces/backup "
                                f"({in_array}= element) in {name}")
                    elif in_array in IDENTITY_FIELDS and not is_new_package:
                        reasons.append(f"changes {in_array}= element in {name}")
                    elif CHECKSUM_FIELD.match(in_array):
                        count = len(re.findall(r"(?<![\w-])SKIP(?![\w-])", line))
                        if sign == "+":
                            skip_added += count
                        else:
                            skip_removed += count
                # .SRCINFO checksum element form is an assignment line,
                # handled above; a bare SKIP element is handled via in_array.
                if parts[-1] in {"PKGBUILD", ".SRCINFO"}:
                    (added_any if sign == "+" else removed_any).extend(_hosts(line))
                is_source_line = any(SOURCE_FIELD.match(f) for f in fields) or \
                    (in_array and SOURCE_FIELD.match(in_array))
                if any(CHECKSUM_FIELD.match(f) for f in fields) or \
                        (in_array and CHECKSUM_FIELD.match(in_array)):
                    checksum_refs |= set(VAR_REF_RE.findall(line))
                if is_source_line:
                    referenced_vars |= set(VAR_REF_RE.findall(line))
                    source_refs |= set(VAR_REF_RE.findall(line))
                    if VCS_SOURCE_RE.search(line):
                        if sign == "+":
                            vcs_added += len(VCS_SOURCE_RE.findall(line))
                        else:
                            vcs_removed += len(VCS_SOURCE_RE.findall(line))
                    hosts = _hosts(line)
                    if sign == "+" and "://" in line and not hosts:
                        reasons.append(
                            f"introduces an unverifiable source host in {name}: "
                            f"{stripped[:80]}")
                    (added_sources if sign == "+" else removed_sources).extend(hosts)
                if "url" in fields:
                    referenced_vars |= set(VAR_REF_RE.findall(line))
                    url_refs |= set(VAR_REF_RE.findall(line))
                    hosts = {host for _scheme, host in _hosts(line)}
                    if sign == "+" and "://" in line and not hosts and not is_new_package:
                        reasons.append(f"introduces an unverifiable url= host in {name}")
                    (added_url_hosts if sign == "+" else removed_url_hosts).update(hosts)
            else:
                # Context lines still tell us which vars source/url use.
                if any(SOURCE_FIELD.match(f) for f in fields) or "url" in fields or \
                        (in_array and SOURCE_FIELD.match(in_array)):
                    referenced_vars |= set(VAR_REF_RE.findall(line))
                    if "url" in fields:
                        url_refs |= set(VAR_REF_RE.findall(line))
                    else:
                        source_refs |= set(VAR_REF_RE.findall(line))
                if any(CHECKSUM_FIELD.match(f) for f in fields) or \
                        (in_array and CHECKSUM_FIELD.match(in_array)):
                    checksum_refs |= set(VAR_REF_RE.findall(line))
            if opened:
                open_field = opened
            elif closes:
                open_field = None

        # SKIP only for VCS sources: net-new SKIP entries (added minus
        # removed, incl. _s=SKIP interpolated into a checksum array)
        # must be covered by net-new VCS sources in the same file.
        # A rewritten-but-unchanged SKIP (omniroute/muselink bump) nets
        # to zero; a release tarball gaining SKIP has no VCS cover.
        indirect_skip = sum(1 for var in checksum_refs & changed_vars
                            if any(v == "SKIP" for v in changed_values.get(var, [])))
        net_skip = skip_added - skip_removed + indirect_skip
        net_vcs = vcs_added - vcs_removed
        if net_skip > max(net_vcs, 0):
            reasons.append(
                f"introduces a SKIP checksum without a VCS source in {name} "
                f"(SKIP is only for git+/hg+/svn+ sources, not release tarballs)")
        if not is_new_package:
            added_hosts = {host for _s, host in added_sources}
            removed_hosts = {host for _s, host in removed_sources}
            new_hosts = added_hosts - removed_hosts
            if new_hosts:
                reasons.append(
                    f"introduces a new source host in {name}: "
                    + ", ".join(sorted(new_hosts)))
            for scheme, host in added_sources:
                if scheme in INSECURE_SCHEMES and any(
                        s in SECURE_SCHEMES and h == host for s, h in removed_sources):
                    reasons.append(
                        f"downgrades the source transport to {scheme}://{host} in {name}")
            # Multiline element whose opening line is outside the hunk:
            # any new host on a recipe line still holds.
            stray = {h for _s, h in added_any} - {h for _s, h in removed_any} \
                - added_hosts - added_url_hosts
            if stray:
                reasons.append(
                    f"introduces a new source host in {name}: "
                    + ", ".join(sorted(stray)))
            for scheme, host in added_any:
                if scheme in INSECURE_SCHEMES and any(
                        s in SECURE_SCHEMES and h == host for s, h in removed_any):
                    reasons.append(
                        f"downgrades the source transport to {scheme}://{host} in {name}")
            new_url_hosts = added_url_hosts - removed_url_hosts
            if new_url_hosts:
                reasons.append(
                    f"introduces a new url= host in {name}: "
                    + ", ".join(sorted(new_url_hosts)))
            # Variable indirection: _h=evil with source=("https://$_h/…")
            # untouched in context. pkgver/pkgrel are the routine bump.
            # _upstream_tag/_commit-style bumps (flectar, omniroute) are
            # the routine update mechanism too, when the source host is
            # unchanged and the new value is a plain tag/commit token
            # (no slash/host smuggling into the source path).
            host_unchanged = not new_hosts and not stray and not new_url_hosts
            tag_bumps = {var for var in source_refs & changed_vars
                         if TAG_VAR_RE.match(var) and host_unchanged
                         and changed_values.get(var)
                         and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+~-]*", v)
                                 for v in changed_values[var])}
            indirect = (referenced_vars & changed_vars) - {"pkgver", "pkgrel"} - tag_bumps
            if indirect:
                reasons.append(
                    f"changes variable(s) {', '.join(sorted(indirect))} interpolated "
                    f"into source/url in {name}")
    return list(dict.fromkeys(reasons))


def _bin_exception(field, line, pkgbase, is_new_package):
    """A new -bin repack providing/conflicting its own base name merges."""
    if not is_new_package or not pkgbase.endswith("-bin") or \
            field not in {"provides", "conflicts"}:
        return False
    names = [n for n in _element_names(line.split("=", 1)[-1])
             if n not in {"provides", "conflicts", "pkgver", "pkgrel"}]
    return bool(names) and all(n in {pkgbase, pkgbase[:-4]} for n in names)


def pkgbase_from_files(files):
    bases = {str(f.get("filename", "")).split("/")[1]
             for f in files if isinstance(f, dict)
             and str(f.get("filename", "")).startswith("packages/")
             and len(str(f.get("filename", "")).split("/")) > 2}
    return bases.pop() if len(bases) == 1 else ""


def decide(pr, files, branch, built_sha):
    """Return the merge decision dict. Pure."""
    reasons = []
    if not isinstance(pr, dict):
        pr = {}
    if not isinstance(files, list):
        files = []
        reasons.append("the pull request file list evidence is missing")
    author = ((pr.get("user") or {}).get("login") or "") \
        if isinstance(pr.get("user"), dict) else ""
    if author not in BOT_AUTHORS:
        reasons.append(f"author {author or 'unknown'} is not the automation bot")
    if pr.get("state") != "open":
        reasons.append(f"pull request is not open (state={pr.get('state')!r})")
    if pr.get("draft"):
        reasons.append("pull request is a draft")
    if ((pr.get("base") or {}).get("ref") or "") != "main" \
            if isinstance(pr.get("base"), dict) else True:
        reasons.append("base branch is not main")
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    if pr.get("_repo"):
        head_repo = (head.get("repo") or {}).get("full_name") \
            if isinstance(head.get("repo"), dict) else None
        if head_repo != pr.get("_repo"):
            reasons.append(
                "head branch is in a different repository "
                f"({head_repo!r} != {pr.get('_repo')!r})")
    if branch and head.get("ref") and head.get("ref") != branch:
        reasons.append("head branch does not match the branch that was built")
    if head.get("sha") != built_sha:
        reasons.append("head is not the exact commit that was built")
    changed = pr.get("changed_files")
    if not isinstance(changed, int) or isinstance(changed, bool):
        reasons.append("changed_files evidence is missing; diff completeness "
                       "cannot be verified")
    elif changed != len(files):
        reasons.append(
            f"diff evidence is truncated: {len(files)} files listed for "
            f"{changed} changed files")
    labels = {label.get("name") for label in pr.get("labels") or []
              if isinstance(label, dict)}
    if "no-auto-merge" in labels:
        reasons.append("held by the no-auto-merge label")
    reasons.extend(classify_diff(files))
    reasons = list(dict.fromkeys(reasons))
    return {
        "merge": not reasons,
        "reasons": reasons,
        "disposition": "merge" if not reasons else HOLD_DISPOSITION,
        "pkgbase": pkgbase_from_files(files),
        "issue_number": issue_from_branch(branch),
    }


def _get(url, token):
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "arch-binary-repo-auto-merge/1",
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def main():
    branch = os.environ.get("BRANCH", "")

    def hold(reason):
        print(json.dumps({"merge": False, "reasons": [reason],
                          "disposition": HOLD_DISPOSITION,
                          "pkgbase": "", "issue_number": issue_from_branch(branch)}))
        return 0

    repo = os.environ.get("REPO", "")
    number = os.environ.get("PR_NUMBER", "")
    built_sha = os.environ.get("BUILT_SHA", "")
    token = os.environ.get("GH_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
        return hold("invalid repository name")
    if not re.fullmatch(r"[0-9]+", number or ""):
        return hold("invalid pull request number")
    base = f"https://api.github.com/repos/{repo}/pulls/{number}"
    try:
        pr = _get(base, token)
        if not isinstance(pr, dict):
            return hold("could not read the pull request diff: malformed PR payload")
        pr["_repo"] = repo
        files, page = [], 1
        while True:
            batch = _get(f"{base}/files?per_page=100&page={page}", token)
            if not isinstance(batch, list):
                return hold("could not read the pull request diff: malformed files payload")
            files.extend(batch)
            if len(batch) < 100:
                break
            page += 1
    except Exception as error:  # fail closed, with a reason to comment
        return hold(f"could not read the pull request diff: {error}")
    print(json.dumps(decide(pr, files, branch, built_sha)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
