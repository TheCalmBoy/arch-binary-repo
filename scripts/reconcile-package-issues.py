"""Daily backstop: close done package requests the fast path missed.

A cancelled run cannot comment, and a lost dispatch cannot close its
issue. This sweep lists open add-package issues (paginated, oldest
first), verifies each requested package against the live published
status using the resolver's own name normalisation, and closes the ones
that are genuinely done with a comment naming the published version.
Requests that are not published yet are left exactly as they are.  One
bad issue never kills the sweep: failures are isolated per issue,
counted, and reflected in the exit code.  Closing is ordered
comment -> close -> label cleanup, so a failure can never strand an
open issue outside the labelled sweep, and an existing sweep comment is
not duplicated.
"""
import importlib.util
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _load_module(name, filename):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


verify = _load_module("verify_published", "verify-published.py")
_resolver = _load_module("resolve_package", "resolve-package.py")
normalise = _resolver.normalise

MAX_API_BYTES = 2 * 1024 * 1024
MAX_PAGES = 100
SWEEP_MARKER = "(Closed by the daily reconciliation sweep.)"
NO_RESPONSE = frozenset({"_no response_", "n/a", "na", "none", "-", ""})
VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~:-]*$")
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _usable_name(value):
    value = (value or "").strip().strip("`'\"").strip()
    if value.lower() in NO_RESPONSE or value.startswith("#"):
        return ""
    return value


def request_name(title, body):
    """Package name a request issue asks for. Pure.

    An empty/_No response_/N/A form field is no name at all -- never the
    literal heading -- and falls through to the title, then the first
    non-heading body line.
    """
    body = body or ""
    match = re.search(r"(?ims)^###[ \t]*Package name[ \t]*\n+[ \t]*([^\n]+)", body)
    if match:
        name = _usable_name(match.group(1))
        if name:
            return name
    title = re.sub(r"(?i)^(?:\[request\]|add package:|package request:)\s*",
                   "", (title or "").strip()).strip()
    name = _usable_name(title)
    if name:
        return name
    for line in body.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            name = _usable_name(line)
            if name:
                return name
    return ""


def candidate_pkgbases(name):
    """Names to check in the live status for one request. Pure.

    Uses resolve-package.py's normalise() -- the same cleaning intake
    used to publish the package -- so "Foo Linux" finds foo-bin and a
    foo-bin request also matches a plain foo source build.  A pasted
    GitHub repo URL reduces to its repo segment.
    """
    raw = _usable_name(name)
    if not raw:
        return []
    url = re.match(r"(?i)^(?:https?://)?(?:www\.)?github\.com/"
                   r"[^/\s]+/([^/\s#?]+)", raw)
    if url:
        raw = re.sub(r"\.git$", "", url.group(1))
    cleaned = normalise(raw)
    if not cleaned:
        return []
    candidates = [cleaned]
    if cleaned.endswith("-bin"):
        candidates.append(cleaned[:-4])
    else:
        candidates.append(cleaned + "-bin")
    return [candidate for candidate in candidates if candidate]


def done_entry(status, name):
    """Published entry proving this request is done, or None. Pure.

    Presence alone is not proof: the entry must carry a plausible
    version, so a half-written status cannot close a request with a
    comment claiming "`foo` None is verified".
    """
    for pkgbase in candidate_pkgbases(name):
        entry = verify.find_package(status, pkgbase)
        if entry is not None:
            version = entry.get("version")
            if isinstance(version, str) and VERSION.fullmatch(version):
                return entry
    return None


def parse_dry_run(raw):
    """DRY_RUN semantics: explicit truthy/falsy, anything else is an error.

    A safety flag must never silently mean "live" because it was
    capitalised: unknown values raise so the sweep refuses to run.
    """
    value = (raw or "").strip().lower()
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("false", "0", "no", "off", ""):
        return False
    raise ValueError(f"DRY_RUN must be true/false, got {raw!r}")


def _api_page(method, path, token, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        f"https://api.github.com{path}", data=data, method=method, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "arch-binary-repo-reconcile/1",
        })
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read(MAX_API_BYTES + 1)
        if len(body) > MAX_API_BYTES:
            raise ValueError("GitHub API response exceeds size limit")
        text = body.decode("utf-8")
        return (json.loads(text) if text else None), response.headers


def _api(method, path, token, payload=None):
    return _api_page(method, path, token, payload)[0]


def _next_page(headers):
    link = headers.get("Link", "") if headers is not None else ""
    for part in link.split(","):
        match = re.match(r'\s*<([^>]+)>\s*;\s*rel="next"', part)
        if match:
            parsed = urllib.parse.urlparse(match.group(1))
            if parsed.scheme == "https" and parsed.hostname == "api.github.com":
                return parsed.path + ("?" + parsed.query if parsed.query else "")
    return None


def list_open_issues(repo, token):
    """Every open add-package issue, oldest first, following pagination."""
    path = (f"/repos/{repo}/issues?state=open&labels=add-package"
            "&per_page=100&sort=created&direction=asc")
    issues, seen = [], set()
    for _page in range(MAX_PAGES):
        batch, headers = _api_page("GET", path, token)
        if not isinstance(batch, list):
            raise ValueError("GitHub issues response is not a list")
        for issue in batch:
            number = issue.get("number") if isinstance(issue, dict) else None
            if number not in seen:
                seen.add(number)
                issues.append(issue)
        path = _next_page(headers)
        if not path:
            return issues
    raise ValueError(f"add-package issue list exceeds {MAX_PAGES} pages")


def _already_commented(repo, number, token, pkgbase):
    comments = _api("GET", f"/repos/{repo}/issues/{number}/comments"
                           "?per_page=100", token) or []
    return any(isinstance(comment, dict)
               and SWEEP_MARKER in (comment.get("body") or "")
               and f"`{pkgbase}`" in (comment.get("body") or "")
               for comment in comments)


def _close_issue(repo, issue, entry, token):
    number = issue["number"]
    pkgbase, version = entry["pkgbase"], entry["version"]
    if not _already_commented(repo, number, token, pkgbase):
        _api("POST", f"/repos/{repo}/issues/{number}/comments", token, {
            "body": (f"`{pkgbase}` {version} is verified in the live published "
                     f"repository, so this request is done. Install it with "
                     f"`sudo pacman -Syu {pkgbase}`. {SWEEP_MARKER}")})
    # Close before touching labels: a failure after this point leaves a
    # closed issue (harmless), never an open unlabelled one the sweep
    # can no longer find.
    _api("PATCH", f"/repos/{repo}/issues/{number}", token,
         {"state": "closed", "state_reason": "completed"})
    for label in ("add-package", "build-failure"):
        try:
            _api("DELETE",
                 f"/repos/{repo}/issues/{number}/labels/"
                 f"{urllib.parse.quote(label)}", token)
        except Exception as error:
            print(f"#{number}: closed, but label {label} removal failed: "
                  f"{error}", file=sys.stderr)


def main():
    repo = os.environ.get("REPO", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    try:
        dry_run = parse_dry_run(os.environ.get("DRY_RUN", ""))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(f"reconcile: dry_run={str(dry_run).lower()} repo={repo or '(unset)'}")
    if not REPO.fullmatch(repo):
        print("REPO must be owner/repo", file=sys.stderr)
        return 2
    if not token and not dry_run:
        print("GH_TOKEN is required for a live sweep", file=sys.stderr)
        return 2
    try:
        status = verify.fetch_status()
        verify.find_package(status, "__reconcile_probe__")
    except Exception as error:
        print(f"could not read live repository status: {error}", file=sys.stderr)
        return 2
    numbers = []
    for part in os.environ.get("ISSUE_NUMBERS", "").split(","):
        part = part.strip()
        if part and part not in numbers:
            numbers.append(part)
    failures = 0
    if numbers:
        if not all(number.isdigit() for number in numbers):
            print("ISSUE_NUMBERS must be comma-separated issue numbers",
                  file=sys.stderr)
            return 2
        issues = []
        for number in numbers:
            try:
                issue = _api("GET", f"/repos/{repo}/issues/{number}", token)
            except Exception as error:
                failures += 1
                print(f"#{number}: fetch failed, skipping: {error}",
                      file=sys.stderr)
                continue
            if isinstance(issue, dict) and issue.get("state") == "open":
                issues.append(issue)
    else:
        try:
            issues = list_open_issues(repo, token)
        except Exception as error:
            print(f"could not list open issues: {error}", file=sys.stderr)
            return 2
    print(f"sweeping {len(issues)} open request(s)")
    closed = 0
    for issue in issues:
        try:
            if not isinstance(issue, dict) or "pull_request" in issue:
                continue
            number = issue["number"]
            name = request_name(issue.get("title"), issue.get("body"))
            entry = done_entry(status, name) if name else None
            if entry is None:
                print(f"#{number} {name!r}: not published yet, leaving open")
                continue
            print(f"#{number} {name!r}: {entry['pkgbase']} "
                  f"{entry['version']} is published"
                  + (" (dry run)" if dry_run else ", closing"))
            if dry_run:
                continue
            _close_issue(repo, issue, entry, token)
            closed += 1
        except Exception as error:
            failures += 1
            print(f"issue {issue.get('number') if isinstance(issue, dict) else '?'}: "
                  f"failed, leaving for next sweep: {error}", file=sys.stderr)
    print(f"closed {closed} done request(s), {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
