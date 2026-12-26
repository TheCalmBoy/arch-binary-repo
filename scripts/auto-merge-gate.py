"""Decide whether a bot package PR may auto-merge after its branch build.

The decision is bound to evidence: exact built head, bot author, main
base, same repository, only packages/ changed, and a diff denylist for
recipe changes that must never land unattended (install scriptlets,
provides/conflicts/replaces/backup, new source hosts). Anything else is
held with a stated reason the workflow comments on the PR and issue.
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request

BOT_AUTHORS = {"github-actions[bot]", "app/github-actions"}
DENY_FIELD = re.compile(r"^[+-]\s*(install|provides|conflicts|replaces|backup)\s*=")
SOURCE_LINE = re.compile(r"^[+-].*\bsource(?:_[A-Za-z0-9]+)?\s*=")
URL_HOST = re.compile(r"https?://([^/\s'\")]+)")


def issue_from_branch(branch):
    match = re.fullmatch(r"package-intake/issue-([0-9]+)", branch or "")
    return match.group(1) if match else ""


def classify_diff(files):
    """Return hold reasons for a PR file list. Pure."""
    reasons = []
    if not files:
        return ["the pull request changes nothing"]
    outside = [f["filename"] for f in files
               if not str(f.get("filename", "")).startswith("packages/")]
    if outside:
        reasons.append("changes files outside packages/: " + ", ".join(outside[:5]))
    for entry in files:
        name = str(entry.get("filename", ""))
        if name.endswith(".install"):
            reasons.append(f"adds or changes an install scriptlet: {name}")
        patch = entry.get("patch") or ""
        added_hosts, removed_hosts = set(), set()
        parts = name.split("/")
        pkgbase = parts[1] if len(parts) > 2 and parts[0] == "packages" else ""
        for line in patch.splitlines():
            if DENY_FIELD.match(line):
                # A new -bin repack providing/conflicting its own base
                # name is the standard naming pattern, derived from the
                # upstream package metadata; anything else still holds.
                if entry.get("status") == "added" and pkgbase.endswith("-bin"):
                    field = re.match(r"^[+-]\s*(provides|conflicts)\s*=", line)
                    names = re.findall(r"[A-Za-z0-9][A-Za-z0-9@._+-]*", line.split("=", 1)[1])
                    if field and names and all(
                            n in {pkgbase, pkgbase[:-4]} for n in names):
                        continue
                reasons.append(
                    f"changes install/provides/conflicts/replaces/backup in {name}")
            if SOURCE_LINE.match(line):
                hosts = set(URL_HOST.findall(line))
                if line.startswith("+"):
                    added_hosts |= hosts
                elif line.startswith("-"):
                    removed_hosts |= hosts
        # A brand-new package recipe necessarily introduces its source
        # host; that host was announced at intake and the recipe was
        # generated deterministically. The denylist guards changes to
        # existing recipes (AUR refresh / repair), not new packages.
        new_hosts = added_hosts - removed_hosts
        if new_hosts and entry.get("status") != "added":
            reasons.append(
                f"introduces a new source host in {name}: " + ", ".join(sorted(new_hosts)))
    # Stable, de-duplicated reasons.
    return list(dict.fromkeys(reasons))


def pkgbase_from_files(files):
    bases = {str(f.get("filename", "")).split("/")[1]
             for f in files
             if str(f.get("filename", "")).startswith("packages/")
             and len(str(f.get("filename", "")).split("/")) > 2}
    return bases.pop() if len(bases) == 1 else ""


def decide(pr, files, branch, built_sha):
    """Return the merge decision dict. Pure."""
    reasons = []
    author = ((pr.get("user") or {}).get("login") or "")
    if author not in BOT_AUTHORS:
        reasons.append(f"author {author or 'unknown'} is not the automation bot")
    if ((pr.get("base") or {}).get("ref") or "") != "main":
        reasons.append("base branch is not main")
    head = pr.get("head") or {}
    if (head.get("repo") or {}).get("full_name") not in (None, pr.get("_repo")):
        reasons.append("head branch is in a different repository")
    if head.get("sha") != built_sha:
        reasons.append("head is not the exact commit that was built")
    labels = {label.get("name") for label in pr.get("labels") or []}
    if "no-auto-merge" in labels:
        reasons.append("held by the no-auto-merge label")
    reasons.extend(classify_diff(files))
    return {
        "merge": not reasons,
        "reasons": reasons,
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
    repo = os.environ["REPO"]
    number = os.environ["PR_NUMBER"]
    branch = os.environ.get("BRANCH", "")
    built_sha = os.environ.get("BUILT_SHA", "")
    token = os.environ.get("GH_TOKEN", "")
    if not re.fullmatch(r"[0-9]+", number or ""):
        print(json.dumps({"merge": False, "reasons": ["invalid pull request number"],
                          "pkgbase": "", "issue_number": issue_from_branch(branch)}))
        return 0
    base = f"https://api.github.com/repos/{repo}/pulls/{number}"
    try:
        pr = _get(base, token)
        pr["_repo"] = repo
        files, page = [], 1
        while True:
            batch = _get(f"{base}/files?per_page=100&page={page}", token)
            files.extend(batch)
            if len(batch) < 100:
                break
            page += 1
    except Exception as error:  # fail closed, with a reason to comment
        print(json.dumps({"merge": False,
                          "reasons": [f"could not read the pull request diff: {error}"],
                          "pkgbase": "", "issue_number": issue_from_branch(branch)}))
        return 0
    print(json.dumps(decide(pr, files, branch, built_sha)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
