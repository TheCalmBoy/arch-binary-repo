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
# Wide enough that an exact-name repository is not crowded out of the
# results by more-starred lookalikes before exactness is even checked.
GITHUB_SEARCH = "https://api.github.com/search/repositories?q={name}+in:name&sort=stars&per_page=30"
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
    parsed = urllib.parse.urlparse(url)
    # Exact host and scheme only: a substring check would hand the token to
    # api.github.com.evil.example or evil.example/?api.github.com.
    if token and parsed.scheme == "https" and parsed.hostname == "api.github.com":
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
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        return found

    def votes(item):
        value = item.get("NumVotes")
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    results = sorted((item for item in payload["results"] if isinstance(item, dict)),
                     key=lambda item: (item.get("Name") != name,
                                       -votes(item), str(item.get("Name") or "")))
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
            "votes": votes(item),
            "build_method": build_method,
            "description": (item.get("Description") or "")[:160],
        })
    return found


def candidate_for_repo(full_name, token=None):
    """Best x86_64 Linux artifact from one named GitHub repository."""
    if not isinstance(full_name, str) or not re.fullmatch(
            r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full_name):
        return None
    return _candidate_from_repos(
        [{"full_name": full_name, "stargazers_count": 0, "_exact": True}], token)


def github_candidate(name, token=None):
    """Best x86_64 Linux artifact from the most relevant GitHub repository.

    An exact normalised repository-name match beats a more-starred
    lookalike: a bare name request must not silently build a typosquat.
    If an exact-name repository exists but has no usable release, this
    fails closed (``None``) instead of falling through to a lookalike —
    the exact repository failing is evidence, not an invitation to guess.
    A non-exact pick is only made when no exact repository exists at all,
    and it is flagged ``exact: False`` in the candidate.
    """
    try:
        search = json.loads(_get(GITHUB_SEARCH.format(name=urllib.parse.quote(name)), token=token))
    except (urllib.error.URLError, ValueError, TimeoutError):
        return None
    if not isinstance(search, dict) or not isinstance(search.get("items"), list):
        return None
    items = []
    for repo in search["items"]:
        if not isinstance(repo, dict) or not isinstance(repo.get("full_name"), str):
            continue
        exact = normalise(repo["full_name"].split("/")[-1]) == name
        items.append({**repo, "_exact": exact})
    items.sort(key=lambda repo: not repo["_exact"])
    exact_items = [repo for repo in items if repo["_exact"]]
    if exact_items:
        return _candidate_from_repos(exact_items[:3], token)
    return _candidate_from_repos(items[:3], token)


_SELECTOR = None


def _selector_module():
    global _SELECTOR
    if _SELECTOR is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "select_artifact", Path(__file__).with_name("select-artifact.py"))
        if spec is None or spec.loader is None:
            raise ImportError("cannot load select-artifact.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _SELECTOR = module
    return _SELECTOR


def _candidate_from_repos(repos, token=None):
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        full_name = repo.get("full_name")
        if not isinstance(full_name, str) or not re.fullmatch(
                r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full_name):
            continue
        quoted = "/".join(urllib.parse.quote(part, safe="") for part in full_name.split("/"))
        try:
            release = json.loads(_get(GITHUB_RELEASE.format(repo=quoted), token=token))
        except (urllib.error.URLError, ValueError, TimeoutError):
            continue
        if not isinstance(release, dict) or not isinstance(release.get("assets"), list):
            continue
        assets = [asset for asset in release["assets"]
                  if isinstance(asset, dict) and asset.get("name")]
        if not assets:
            continue
        try:
            ranked = _selector_module().rank_assets(
                [{"tag_name": release.get("tag_name"), "assets": assets}])
        except (ImportError, ValueError, TypeError):
            return None
        selected = ranked.get("selected") if isinstance(ranked, dict) else None
        if not isinstance(selected, dict) or not selected.get("name"):
            continue
        stars = repo.get("stargazers_count")
        return {
            "repo": full_name,
            "exact": bool(repo.get("_exact")),
            "stars": stars if isinstance(stars, (int, float)) else 0,
            "tag": release.get("tag_name"),
            "asset_name": selected["name"],
            "tier": selected.get("tier"),
            "asset_size": selected.get("size"),
            "reason": selected.get("reason"),
        }
    return None


def choose(aur, github, name=None):
    """Decide the source. Pure, so the rule is testable without a network.

    Only an AUR entry named exactly ``name`` or ``name-bin`` may be picked.
    AUR search is a substring search: ``git-lfs-bin`` is not a repack of
    ``git``, and a substring binary must never beat the exact-name source
    recipe. Substring hits stay in the evidence list, never the pick.
    Without ``name``, the first AUR entry (aur_candidates sorts exact
    first) defines the name, preserving the old call shape.
    """
    aur = [item for item in (aur or []) if isinstance(item, dict) and item.get("pkgbase")]
    if name:
        wanted = {name, f"{name}-bin"}
    elif aur:
        base = str(aur[0]["pkgbase"]).removesuffix("-bin")
        wanted = {base, f"{base}-bin"}
    else:
        wanted = set()
    eligible = [item for item in aur if item["pkgbase"] in wanted]
    binary = next((item for item in eligible if item.get("build_method") == "upstream_binary"), None)
    source = next((item for item in eligible if item.get("build_method") == "source_build"), None)
    unknown = next((item for item in eligible if item.get("build_method") == "unknown"), None)
    exact_note = "" if not github or github.get("exact", True) else \
        " (non-exact repository name match; no exact-name repository exists)"

    if github and github.get("tier") in (TIER_NATIVE, TIER_ARCHIVE):
        return ("github", github,
                f"{github['repo']} ships {github['asset_name']} — the vendor's own "
                f"{'Arch package' if github['tier'] == TIER_NATIVE else 'archive'}, so no recipe needs to be written"
                + exact_note)
    if binary:
        return ("aur", binary,
                f"the AUR already repacks the vendor binary as {binary['pkgbase']} "
                f"({binary['version']}), so nothing has to be compiled")
    if github and github.get("tier") in (TIER_DEB, TIER_RPM, TIER_APPIMAGE):
        return ("github", github,
                f"no binary AUR recipe exists; {github['repo']} ships {github['asset_name']} "
                f"({github.get('reason') or 'best ranked artifact'}), which this repository can repackage"
                + exact_note)
    if source:
        return ("aur", source,
                f"the only recipe is {source['pkgbase']} ({source['version']}), a source build")
    if github and github.get("tier") == 6:
        # Unmarked archive: no Linux/arch marker, the source-tarball shape.
        # Never an autonomous pick from a bare name.
        return (None, None,
                f"{github['repo']} only ships an unmarked archive "
                f"({github['asset_name']}) with no Linux/architecture marker; "
                "refusing to guess it is a prebuilt Linux artifact")
    if unknown:
        return (None, None,
                f"an AUR recipe exists ({unknown['pkgbase']}) but its build method "
                "could not be verified; refusing to guess")
    if aur:
        names = ", ".join(str(item["pkgbase"]) for item in aur[:4])
        return (None, None,
                f"only substring AUR matches were found ({names}); none is the "
                "exact package, and no usable GitHub release asset was found")
    return (None, None, "no AUR recipe and no usable GitHub release asset was found")


def resolve(name, token=None):
    normalised = normalise(name)
    if normalised.endswith("-bin"):
        normalised = normalised[:-4]
    if not normalised:
        raise ValueError(f"invalid package name: {name!r}")
    aur = aur_candidates(normalised, token=token)
    github = github_candidate(normalised, token=token)
    kind, pick, reason = choose(aur, github, name=normalised)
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
