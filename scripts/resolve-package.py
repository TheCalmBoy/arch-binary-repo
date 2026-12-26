"""Turn a bare package name into a concrete source choice.

The issue form used to demand an exact repository and asset filename, which meant
the artifact ranking could only give advice nobody acted on. Here the name is the
input, the ranking is the decision, and an explicitly named asset stays an
override.

Every step is evidence: AUR candidates carry the recipe's real build method, a
GitHub candidate carries the ranked release assets. The choice is one documented
rule, not a guess.
"""
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_metadata  # noqa: E402

AUR_RPC = "https://aur.archlinux.org/rpc/?v=5&type=search&arg={name}"
AUR_PKGBUILD = "https://aur.archlinux.org/cgit/aur.git/plain/PKGBUILD?h={name}"
GITHUB_SEARCH = "https://api.github.com/search/repositories?q={name}+in:name&sort=stars&per_page=5"
GITHUB_RELEASE = "https://api.github.com/repos/{repo}/releases/latest"
NOISE = {"app", "desktop", "client", "the", "for", "linux"}
TIER_NATIVE, TIER_ARCHIVE, TIER_DEB, TIER_RPM, TIER_APPIMAGE = 1, 2, 3, 4, 5


def normalise(name):
    """Reduce free text to the token upstream projects use for themselves."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(name).strip().lower()).strip("-")
    words = [word for word in cleaned.split("-") if word and word not in NOISE]
    return "-".join(words) or cleaned


def _get(url, accept="application/vnd.github+json", token=None):
    headers = {"Accept": accept, "User-Agent": "arch-binary-repo-intake/1"}
    if token and urllib.parse.urlparse(url).hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def aur_candidates(name, token=None):
    """AUR packages whose name matches, with the recipe's real build method."""
    found = []
    try:
        payload = json.loads(_get(AUR_RPC.format(name=urllib.parse.quote(name)), token=token))
    except (urllib.error.URLError, ValueError, TimeoutError):
        return found
    results = sorted(payload.get("results") or [],
                     key=lambda item: (item.get("Name") != name,
                                       -(item.get("NumVotes") or 0), item.get("Name") or ""))
    for item in results[:4]:
        pkgbase = item.get("Name")
        if not pkgbase:
            continue
        try:
            recipe = _get(AUR_PKGBUILD.format(name=urllib.parse.quote(pkgbase)),
                          accept="text/plain", token=token).decode("utf-8", errors="replace")
            build_method = package_metadata.detect_build_method(recipe)
        except (urllib.error.URLError, TimeoutError):
            build_method = "unknown"
        found.append({
            "pkgbase": pkgbase,
            "version": item.get("Version"),
            "votes": item.get("NumVotes") or 0,
            "build_method": build_method,
            "description": (item.get("Description") or "")[:160],
        })
    return found


def candidate_for_repo(full_name, token=None):
    """Best x86_64 Linux artifact from one named GitHub repository."""
    return _candidate_from_repos([{"full_name": full_name, "stargazers_count": 0}], token)


def github_candidate(name, token=None):
    """Best x86_64 Linux artifact from the most relevant GitHub repository.

    An exact normalised repository-name match beats a more-starred
    lookalike: a bare name request must not silently build a typosquat.
    """
    try:
        search = json.loads(_get(GITHUB_SEARCH.format(name=urllib.parse.quote(name)), token=token))
    except (urllib.error.URLError, ValueError, TimeoutError):
        return None
    items = sorted(search.get("items") or [],
                   key=lambda repo: normalise(str(repo.get("full_name", "")).split("/")[-1]) != name)
    return _candidate_from_repos(items[:3], token)


def _candidate_from_repos(repos, token=None):
    for repo in repos:
        full_name = repo.get("full_name")
        if not full_name:
            continue
        try:
            release = json.loads(_get(GITHUB_RELEASE.format(repo=full_name), token=token))
        except (urllib.error.URLError, ValueError, TimeoutError):
            continue
        assets = [asset for asset in release.get("assets") or [] if asset.get("name")]
        if not assets:
            continue
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "select_artifact", Path(__file__).with_name("select-artifact.py"))
        if spec is None or spec.loader is None:
            break
        selector = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = selector
        spec.loader.exec_module(selector)
        ranked = selector.rank_assets([{"tag_name": release.get("tag_name"),
                                        "assets": assets}])
        selected = ranked.get("selected") or {}
        if not selected.get("name"):
            continue
        return {
            "repo": full_name,
            "stars": repo.get("stargazers_count") or 0,
            "tag": release.get("tag_name"),
            "asset_name": selected["name"],
            "tier": selected.get("tier"),
            "asset_size": selected.get("size"),
            "reason": selected.get("reason"),
        }
    return None


def choose(aur, github):
    """Decide the source. Pure, so the rule is testable without a network."""
    binary = next((item for item in aur if item["build_method"] == "upstream_binary"), None)
    source = next((item for item in aur if item["build_method"] == "source_build"), None)

    if github and github.get("tier") in (TIER_NATIVE, TIER_ARCHIVE):
        return ("github", github,
                f"{github['repo']} ships {github['asset_name']} — the vendor's own "
                f"{'Arch package' if github['tier'] == TIER_NATIVE else 'archive'}, so no recipe needs to be written")
    if binary:
        return ("aur", binary,
                f"the AUR already repacks the vendor binary as {binary['pkgbase']} "
                f"({binary['version']}), so nothing has to be compiled")
    if github and github.get("tier") in (TIER_DEB, TIER_RPM, TIER_APPIMAGE):
        return ("github", github,
                f"no binary AUR recipe exists; {github['repo']} ships {github['asset_name']} "
                f"({github.get('reason') or 'best ranked artifact'}), which this repository can repackage")
    if source:
        return ("aur", source,
                f"the only recipe is {source['pkgbase']} ({source['version']}), a source build")
    return (None, None, "no AUR recipe and no usable GitHub release asset was found")


def resolve(name, token=None):
    normalised = normalise(name)
    if normalised.endswith("-bin"):
        normalised = normalised[:-4]
    aur = aur_candidates(normalised, token=token)
    github = github_candidate(normalised, token=token)
    kind, pick, reason = choose(aur, github)
    resolution = {"query": name, "normalised": normalised, "source_type": kind,
                  "reason": reason, "aur": aur, "github": github}
    if kind == "aur" and pick:
        resolution.update({"pkgbase": pick["pkgbase"], "aur_name": pick["pkgbase"],
                           "github_repo": "", "asset_name": ""})
    elif kind == "github" and pick:
        pkgbase = f"{normalise(pick['repo'].split('/')[-1])}-bin"
        resolution.update({"pkgbase": pkgbase, "aur_name": "", "github_repo": pick["repo"],
                           "asset_name": pick["asset_name"]})
    return resolution


def main():
    if len(sys.argv) < 2 or not sys.argv[1].strip():
        raise SystemExit("usage: resolve-package.py NAME")
    import os
    result = resolve(sys.argv[1], token=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
