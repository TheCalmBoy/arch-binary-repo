"""Daily backstop: close done package requests the fast path missed.

A cancelled run cannot comment, and a lost dispatch cannot close its
issue. This sweep lists open add-package issues, verifies each requested
package against the live published status, and closes the ones that are
genuinely done with a comment naming the published version. Requests
that are not published yet are left exactly as they are.
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "verify_published", Path(__file__).with_name("verify-published.py"))
verify = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = verify
_spec.loader.exec_module(verify)


def request_name(title, body):
    """Package name a request issue asks for. Pure."""
    body = body or ""
    match = re.search(r"(?ms)^### Package name\s*\n+\s*([^\n]+)", body)
    if match and match.group(1).strip() not in {"_No response_", "N/A"}:
        return match.group(1).strip()
    title = re.sub(r"(?i)^add package:\s*", "", (title or "").strip()).strip()
    if title:
        return title
    first = next((line.strip() for line in body.splitlines() if line.strip()), "")
    return first


def candidate_pkgbases(name):
    """Names to check in the live status for one request. Pure."""
    cleaned = re.sub(r"[^A-Za-z0-9@._+-]+", "-", (name or "").strip().lower()).strip("-")
    if not cleaned:
        return []
    candidates = [cleaned]
    if not cleaned.endswith("-bin"):
        candidates.append(cleaned + "-bin")
    return candidates


def done_entry(status, name):
    """Published entry proving this request is done, or None. Pure."""
    for pkgbase in candidate_pkgbases(name):
        entry = verify.find_package(status, pkgbase)
        if entry is not None:
            return entry
    return None


def _api(method, path, token, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        f"https://api.github.com{path}", data=data, method=method, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "arch-binary-repo-reconcile/1",
        })
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read().decode("utf-8")
        return json.loads(body) if body else None


def main():
    repo = os.environ["REPO"]
    token = os.environ.get("GH_TOKEN", "")
    dry_run = os.environ.get("DRY_RUN", "") == "true"
    try:
        status = verify.fetch_status()
    except Exception as error:
        print(f"could not read live repository status: {error}", file=sys.stderr)
        return 2
    numbers = [n.strip() for n in os.environ.get("ISSUE_NUMBERS", "").split(",") if n.strip()]
    if numbers:
        # Explicit list: backlog cleanup for requests that predate the
        # add-package label. Same live verification before closing.
        if not all(n.isdigit() for n in numbers):
            print("ISSUE_NUMBERS must be comma-separated issue numbers", file=sys.stderr)
            return 2
        issues = [_api("GET", f"/repos/{repo}/issues/{n}", token) for n in numbers]
        issues = [issue for issue in issues if issue.get("state") == "open"]
    else:
        issues = _api("GET", f"/repos/{repo}/issues?state=open&labels=add-package&per_page=100", token)
    closed = 0
    for issue in issues or []:
        if "pull_request" in issue:
            continue
        name = request_name(issue.get("title"), issue.get("body"))
        entry = done_entry(status, name)
        if entry is None:
            print(f"#{issue['number']} {name}: not published yet, leaving open")
            continue
        pkgbase, version = entry.get("pkgbase"), entry.get("version")
        print(f"#{issue['number']} {name}: {pkgbase} {version} is published"
              + (" (dry run)" if dry_run else ", closing"))
        if dry_run:
            continue
        _api("POST", f"/repos/{repo}/issues/{issue['number']}/comments", token, {
            "body": (f"`{pkgbase}` {version} is verified in the live published "
                     f"repository, so this request is done. Install it with "
                     f"`sudo pacman -Syu {pkgbase}`. (Closed by the daily "
                     f"reconciliation sweep.)")})
        for label in ("add-package", "build-failure"):
            try:
                _api("DELETE",
                     f"/repos/{repo}/issues/{issue['number']}/labels/"
                     f"{urllib.parse.quote(label)}", token)
            except Exception:
                pass
        _api("PATCH", f"/repos/{repo}/issues/{issue['number']}", token,
             {"state": "closed", "state_reason": "completed"})
        closed += 1
    print(f"closed {closed} done request(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
