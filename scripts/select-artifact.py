#!/usr/bin/env python3
"""Deterministically pick the best prebuilt artifact from a GitHub release listing.

The intake flow used to require a human to name the exact release asset. This
module replaces that with a documented, testable ranking, so the same release
JSON always produces the same choice, and ``explain_selection`` renders that
choice for a PR body or a workflow log.

Rules, in the order they are applied
------------------------------------
1. Release gate. Assets of draft releases are never eligible. A stable release
   is preferred over a prerelease: prereleases only win the tier when that tier
   has no asset in any stable release.
2. Never eligible: source snapshots (``-src``/``-source``), Windows and macOS
   installers (``.exe``/``.msi``/``.dmg``/``.pkg``), Android packages
   (``.apk``), archives that are not installers (``.zip``/``.7z``), updater
   metadata (``.blockmap``/``.zsync``), signatures and checksum files
   (``.sig``/``.asc``/``.sha256``/``.sha256sums``/``.sha512``/``.md5``/
   ``.txt``), browser extension bundles (``.crx``/``.xpi``), assets without a
   download URL, and builds for a different CPU family (``aarch64``/``arm64``,
   ``i386``/``i686``, ``armv7``/``armhf``, ``riscv64``, ``ppc64le``, ``s390x``).
3. Tier order (lower wins): 1 native Arch package (``.pkg.tar.zst`` /
   ``.pkg.tar.xz``); 2 generic Linux archive (``.tar.gz`` / ``.tar.xz`` /
   ``.tar.zst`` that is not macOS- or Windows-specific); 3 ``.deb``; 4 ``.rpm``;
   5 ``.AppImage``.
4. Within a tier: newest non-draft release first, then a name matching
   ``wanted_arch`` over an arch-neutral name, then the application package over
   a ``-debug``/``-dbg`` package, then the larger file, then the name
   alphabetically. Ordering never depends on input order, hashing or set
   iteration.

Everything except ``main`` is pure: no I/O, no network, no wall clock. Output
lists are capped (``MAX_RANKED`` / ``MAX_REJECTED`` / ``MAX_NOTES``) and input
scanning is bounded (``MAX_RELEASES`` / ``MAX_ASSETS_PER_RELEASE`` /
``MAX_TOTAL_ASSETS``). Only the standard library is used.
"""

import argparse
import json
import sys
from pathlib import Path

MAX_RELEASES = 50
MAX_ASSETS_PER_RELEASE = 200
MAX_TOTAL_ASSETS = 2000
MAX_RANKED = 20
MAX_REJECTED = 20
MAX_NOTES = 20

TIER_NATIVE = 1
TIER_GENERIC = 2
TIER_DEB = 3
TIER_RPM = 4
TIER_APPIMAGE = 5

TIER_LABELS = {
    TIER_NATIVE: "native Arch package",
    TIER_GENERIC: "generic Linux archive",
    TIER_DEB: "Debian package (.deb)",
    TIER_RPM: "RPM package (.rpm)",
    TIER_APPIMAGE: "AppImage",
}

# Why this tier was reached instead of a better one; the first clause of every
# explanation, so a reviewer reads the decision in one line.
TIER_GAP = {
    TIER_NATIVE: "native Arch package is available",
    TIER_GENERIC: "no native Arch package available",
    TIER_DEB: "no native Arch package or generic archive available",
    TIER_RPM: "no native Arch package, generic archive or .deb available",
    TIER_APPIMAGE: "no native Arch package, generic archive, .deb or .rpm available",
}

NATIVE_ARCH_SUFFIXES = (".pkg.tar.zst", ".pkg.tar.xz")
GENERIC_SUFFIXES = (".tar.gz", ".tar.xz", ".tar.zst")

# Checked longest-first so ``.sha256sums`` never degrades to a ``.sha256`` hit.
REJECTED_SUFFIXES = (
    (".sha256sums", "SHA-256 checksum manifest, not a package"),
    (".appimage.zsync", "zsync delta metadata, not a package"),
    (".blockmap", "electron-updater block map, not a package"),
    (".sha256", "SHA-256 checksum file, not a package"),
    (".sha512", "SHA-512 checksum file, not a package"),
    (".md5", "MD5 checksum file, not a package"),
    (".zsync", "zsync delta metadata, not a package"),
    (".exe", "Windows executable (.exe) is not installable on Arch Linux"),
    (".msi", "Windows installer (.msi) is not installable on Arch Linux"),
    (".dmg", "macOS disk image (.dmg)"),
    (".pkg", "macOS installer package (.pkg)"),
    (".apk", "Android package (.apk)"),
    (".crx", "browser extension bundle (.crx)"),
    (".xpi", "browser extension bundle (.xpi)"),
    (".zip", "generic zip archive (source snapshot or browser extension), not an installer"),
    (".7z", "generic 7z archive, not an installer"),
    (".asc", "detached signature, not a package"),
    (".sig", "detached signature, not a package"),
    (".txt", "plain text file (release notes or checksums), not a package"),
)

SOURCE_TOKENS = ("src", "source", "sources")
DEBUG_TOKENS = ("debug", "dbg", "debuginfo", "debugsymbols")

WINDOWS_TOKENS = ("windows", "win32", "win64", "win", "mingw", "msvc", "cygwin")
MACOS_TOKENS = ("darwin", "macos", "mac-os", "osx", "apple", "mac", "universal")

# Families are (canonical key, normalized name tokens). A name carrying a token
# of a family other than the wanted one is rejected as an architecture mismatch.
ARCH_FAMILIES = (
    ("x86_64", ("x86-64", "amd64", "x64")),
    ("aarch64", ("aarch64", "arm64", "armv8")),
    ("i386", ("i386", "i686", "ia32", "x86-32")),
    ("armv7", ("armv7", "armv7h", "armv6", "armv6h", "armhf", "armel", "arm32")),
    ("riscv64", ("riscv64",)),
    ("ppc64le", ("ppc64le", "powerpc64le")),
    ("s390x", ("s390x",)),
)

ARCH_LABELS = {
    "x86_64": "x86_64/amd64",
    "aarch64": "arm64/aarch64",
    "i386": "i386/i686",
    "armv7": "armv7/armhf",
    "riscv64": "riscv64",
    "ppc64le": "ppc64le",
    "s390x": "s390x",
}


def _normalize(text):
    """Lowercase and reduce every non-alphanumeric run to one dash, dash-wrapped."""
    out = []
    pending_dash = False
    for character in str(text).lower():
        if character.isascii() and character.isalnum():
            out.append(character)
            pending_dash = False
        elif not pending_dash:
            out.append("-")
            pending_dash = True
    normalized = "".join(out).strip("-")
    return f"-{normalized}-" if normalized else "-"


def _has_token(normalized, token):
    """Match a whole dash-delimited token, never a substring of a longer word."""
    return f"-{token}-" in normalized


def _arch_label(family):
    return ARCH_LABELS.get(family, family)


def _resolve_arch(wanted_arch):
    key = _normalize(wanted_arch).strip("-") or "x86-64"
    for family, tokens in ARCH_FAMILIES:
        if key in tokens:
            return family, tokens, key
    return key, (key,), key


def _arch_families_in(normalized):
    hits = []
    for family, tokens in ARCH_FAMILIES:
        for token in tokens:
            if _has_token(normalized, token):
                hits.append(family)
                break
    return hits


def _asset_size(value):
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def _published(value):
    return value.strip() if isinstance(value, str) else ""


def _tier_for(lowered):
    """Map a lowercase filename to (tier, kind, reject_reason)."""
    if ".pkg.tar." in lowered:
        if lowered.endswith(NATIVE_ARCH_SUFFIXES):
            return TIER_NATIVE, "native Arch package", None
        return (
            None,
            "",
            "Arch package with unsupported compression (only .pkg.tar.zst and .pkg.tar.xz)",
        )
    if ".appimage" in lowered:
        # An AppImage shipped inside a tarball is still an AppImage: it is not a
        # plain payload a recipe can lay out, so it must not outrank a .deb.
        return TIER_APPIMAGE, "AppImage", None
    if lowered.endswith(GENERIC_SUFFIXES):
        return TIER_GENERIC, "generic Linux archive", None
    if lowered.endswith(".deb"):
        return TIER_DEB, "Debian package (.deb)", None
    if lowered.endswith(".rpm"):
        return TIER_RPM, "RPM package (.rpm)", None
    if lowered.endswith(".appimage"):
        return TIER_APPIMAGE, "AppImage", None
    return None, "", "unrecognised artifact extension (not a package or Linux archive)"


def _classify(name, url, family, tokens, family_key):
    """Classify one asset: tier, arch rank, debug flag, and a rejection reason."""
    verdict = {
        "tier": None,
        "arch_rank": None,
        "arch_note": "",
        "debug": False,
        "kind": "",
        "reject": None,
    }
    label = _arch_label(family)
    stripped = name.strip()
    if not stripped:
        return dict(verdict, reject="asset has no filename")
    if not url:
        return dict(verdict, reject="asset has no browser_download_url")

    lowered = stripped.lower()
    normalized = _normalize(lowered)
    for token in SOURCE_TOKENS:
        if _has_token(normalized, token):
            return dict(verdict, reject="source snapshot or source tarball, not a prebuilt artifact")
    for suffix, reason in REJECTED_SUFFIXES:
        if lowered.endswith(suffix):
            return dict(verdict, reject=reason)

    tier, kind, reject = _tier_for(lowered)
    if reject is not None:
        return dict(verdict, reject=reject)
    verdict = dict(verdict, tier=tier, kind=kind)

    if tier == TIER_GENERIC:
        for token in WINDOWS_TOKENS:
            if _has_token(normalized, token):
                return dict(verdict, reject="Windows-specific archive, not usable on Arch Linux")
        for token in MACOS_TOKENS:
            if _has_token(normalized, token):
                return dict(verdict, reject="macOS-specific archive, not usable on Arch Linux")

    hits = _arch_families_in(normalized)
    if _has_token(normalized, family_key) or family in hits:
        verdict["arch_rank"] = 0
        verdict["arch_note"] = f"name targets {label}"
    elif hits:
        return dict(
            verdict,
            reject=f"architecture mismatch: targets {_arch_label(hits[0])}, wanted {label}",
        )
    else:
        verdict["arch_rank"] = 1
        verdict["arch_note"] = f"name has no architecture marker (arch-neutral for {label})"

    verdict["debug"] = any(_has_token(normalized, token) for token in DEBUG_TOKENS)
    return verdict


def _release_records(releases):
    records = []
    malformed = 0
    for position, release in enumerate(releases):
        if not isinstance(release, dict):
            malformed += 1
            continue
        assets = release.get("assets")
        if not isinstance(assets, list):
            assets = []
        tag = str(release.get("tag_name") or "").strip() or f"<untagged #{position + 1}>"
        records.append(
            {
                "tag": tag,
                "draft": bool(release.get("draft")),
                "prerelease": bool(release.get("prerelease")),
                "published_at": _published(release.get("published_at")),
                "position": position,
                "order": position,
                "assets": assets,
            }
        )
    return records, malformed


def _preference_order(records):
    """Stable releases first, then newest first, then tag: a total order."""
    ordered = sorted(records, key=lambda record: (record["tag"], record["position"]))
    ordered.sort(key=lambda record: record["published_at"], reverse=True)
    ordered.sort(key=lambda record: record["draft"])
    ordered.sort(key=lambda record: record["prerelease"])
    return ordered


def _sort_key(candidate):
    return (
        candidate["tier"],
        candidate["release_order"],
        candidate["arch_rank"],
        candidate["debug"],
        -candidate["size"],
        candidate["name"],
    )


def _tier_gap(tier):
    return TIER_GAP.get(tier, "no preferred artifact type available")


def rank_assets(releases, wanted_arch="x86_64"):
    """Rank a GitHub ``/releases`` JSON array and pick one installable asset."""
    if isinstance(releases, str) or not isinstance(releases, (list, tuple)):
        raise TypeError("releases must be a JSON array of release objects")

    wanted = str(wanted_arch or "").strip() or "x86_64"
    family, tokens, family_key = _resolve_arch(wanted)
    label = _arch_label(family)
    notes = []

    records, malformed_releases = _release_records(releases)
    if malformed_releases:
        notes.append(f"ignored {malformed_releases} malformed release entry/entries (not JSON objects)")
    if not releases:
        notes.append("release listing was empty")
    if len(records) > MAX_RELEASES:
        notes.append(f"release listing truncated to {MAX_RELEASES} of {len(records)} releases")
        records = records[:MAX_RELEASES]

    ordered = _preference_order(records)
    for index, record in enumerate(ordered):
        record["order"] = index

    counts = {"stable": 0, "prerelease": 0, "draft": 0}
    for record in ordered:
        if record["draft"]:
            counts["draft"] += 1
        elif record["prerelease"]:
            counts["prerelease"] += 1
        else:
            counts["stable"] += 1

    candidates = []
    malformed_assets = 0
    truncated_releases = 0
    scanned = 0
    capped = False
    for record in ordered:
        assets = record["assets"]
        if len(assets) > MAX_ASSETS_PER_RELEASE:
            truncated_releases += 1
        for asset in assets[:MAX_ASSETS_PER_RELEASE]:
            if scanned >= MAX_TOTAL_ASSETS:
                capped = True
                break
            scanned += 1
            if not isinstance(asset, dict):
                malformed_assets += 1
                continue
            name = str(asset.get("name") or "")
            url = str(asset.get("browser_download_url") or "")
            verdict = _classify(name, url, family, tokens, family_key)
            reject = verdict["reject"]
            if reject is None and record["draft"]:
                reject = f"draft release {record['tag']} is never eligible"
            candidates.append(
                {
                    "name": name or f"<unnamed asset in {record['tag']}>",
                    "url": url,
                    "size": _asset_size(asset.get("size")),
                    "tier": verdict["tier"],
                    "arch_rank": verdict["arch_rank"],
                    "arch_note": verdict["arch_note"],
                    "debug": verdict["debug"],
                    "kind": verdict["kind"],
                    "release_tag": record["tag"],
                    "release_kind": (
                        "draft" if record["draft"] else ("prerelease" if record["prerelease"] else "stable")
                    ),
                    "release_order": record["order"],
                    "eligible": reject is None,
                    "reject": reject or "",
                }
            )
        if capped:
            break

    if malformed_assets:
        notes.append(f"ignored {malformed_assets} malformed asset entry/entries (not JSON objects)")
    if truncated_releases:
        notes.append(
            f"scanned at most {MAX_ASSETS_PER_RELEASE} assets for {truncated_releases} release(s) with longer asset lists"
        )
    if capped:
        notes.append(f"stopped after {MAX_TOTAL_ASSETS} assets; the listing is larger than the intake needs")

    eligible = [candidate for candidate in candidates if candidate["eligible"]]
    ineligible = [candidate for candidate in candidates if not candidate["eligible"]]
    eligible.sort(key=_sort_key)
    ineligible.sort(key=lambda candidate: (candidate["release_order"], candidate["name"], candidate["url"]))

    total = len(eligible)
    ranked = []
    for index, candidate in enumerate(eligible[:MAX_RANKED]):
        ranked.append(
            {
                "name": candidate["name"],
                "url": candidate["url"],
                "size": candidate["size"],
                "tier": candidate["tier"],
                "eligible": True,
                "reason": (
                    f"{_tier_gap(candidate['tier'])}; {candidate['arch_note']}; "
                    f"{candidate['release_kind']} release {candidate['release_tag']}; rank {index + 1} of {total}"
                ),
            }
        )
    if total > MAX_RANKED:
        notes.append(f"ranked list truncated to {MAX_RANKED} of {total} eligible assets")
    rejected = [
        {"name": candidate["name"], "reason": candidate["reject"]}
        for candidate in ineligible[:MAX_REJECTED]
    ]
    if len(ineligible) > MAX_REJECTED:
        notes.append(f"rejected list truncated to {MAX_REJECTED} of {len(ineligible)} ineligible assets")

    best = eligible[0] if eligible else None
    selected = None
    if best is None:
        if not records:
            reason = "no releases in the listing"
        elif not candidates:
            reason = "no assets in the release listing"
        else:
            reason = f"none of the {len(candidates)} candidate asset(s) is an eligible prebuilt artifact"
            if ineligible:
                reason += f" (first rejection: {ineligible[0]['name']}: {ineligible[0]['reject']})"
        notes.append(f"nothing selected: {reason}")
    else:
        reason = _tier_gap(best["tier"])
        selected = {
            "name": best["name"],
            "url": best["url"],
            "size": best["size"],
            "tier": best["tier"],
            "reason": (
                f"{reason}; {best['arch_note']}; "
                f"{best['release_kind']} release {best['release_tag']}"
            ),
        }

    if records:
        notes.append(
            f"evaluated {scanned} asset(s) across {len(ordered)} release(s): "
            f"{counts['stable']} stable, {counts['prerelease']} prerelease, {counts['draft']} draft"
        )

    prerelease_tags = [record["tag"] for record in ordered if record["prerelease"] and not record["draft"]]
    if prerelease_tags and counts["stable"]:
        prerelease_assets = [candidate for candidate in eligible if candidate["release_kind"] == "prerelease"]
        if prerelease_assets:
            shown = ", ".join(prerelease_tags[:3])
            notes.append(
                f"stable release(s) exist, so prerelease asset(s) from {shown} rank after every stable asset of the same tier"
            )

    if best is not None:
        for tier in range(TIER_NATIVE, best["tier"]):
            blocked = [candidate for candidate in ineligible if candidate["tier"] == tier]
            if not blocked:
                continue
            names = ", ".join(candidate["name"] for candidate in blocked[:3])
            more = "" if len(blocked) <= 3 else f" and {len(blocked) - 3} more"
            notes.append(
                f"tier {tier} ({TIER_LABELS[tier]}) had {len(blocked)} candidate(s) but none eligible: "
                f"{names}{more} ({blocked[0]['reject']})"
            )

        skipped_debug = [
            candidate for candidate in eligible if candidate["debug"] and candidate["tier"] == best["tier"]
        ]
        if skipped_debug and not best["debug"]:
            names = ", ".join(candidate["name"] for candidate in skipped_debug[:3])
            notes.append(f"preferred the application package over debug/symbol asset(s): {names}")

        same_tier = [candidate for candidate in eligible if candidate["tier"] == best["tier"]]
        others = [candidate for candidate in same_tier if candidate is not best]
        if others:
            largest_other = max(candidate["size"] for candidate in others)
            if best["size"] > largest_other:
                notes.append(
                    f"selected the largest eligible tier {best['tier']} asset "
                    f"({best['size']} bytes; next largest {largest_other} bytes)"
                )
            elif best["size"] == largest_other:
                tied = [candidate for candidate in others if candidate["size"] == largest_other]
                notes.append(
                    f"tier {best['tier']} assets tied on size ({best['size']} bytes); "
                    f"{best['name']} won by name order over {tied[0]['name']}"
                )

        if (
            best["release_order"] != 0
            and records
            and not any(candidate["release_order"] == 0 for candidate in eligible)
        ):
            notes.append(
                f"the most preferred release ({ordered[0]['tag']}) ships no eligible artifact; "
                f"selected from {best['release_tag']}"
            )

    return {
        "selected": selected,
        "reason": reason,
        "ranked": ranked,
        "rejected": rejected,
        "notes": notes[:MAX_NOTES],
    }


def explain_selection(result):
    """Render a one-line human summary, short enough for a PR body."""
    selected = (result or {}).get("selected")
    reason = str((result or {}).get("reason") or "").strip().rstrip(".")
    if selected is None:
        return f"No eligible artifact selected: {reason or 'no assets matched the ranking policy'}."
    return f"Selected {selected['name']} (tier {selected['tier']}): {reason or 'best available tier'}."


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Select the best prebuilt artifact from a GitHub releases JSON array."
    )
    parser.add_argument(
        "releases",
        nargs="?",
        default="-",
        help="path to a JSON file holding the releases array, or - for stdin (default)",
    )
    parser.add_argument("--arch", default="x86_64", help="wanted architecture (default: x86_64)")
    parser.add_argument(
        "--explain",
        action="store_true",
        help="print the one-line human summary instead of the full JSON result",
    )
    arguments = parser.parse_args(argv)

    if arguments.releases == "-":
        payload = sys.stdin.read()
    else:
        payload = Path(arguments.releases).read_text(encoding="utf-8")
    data = json.loads(payload)
    if isinstance(data, dict):
        data = data.get("releases", [])
    result = rank_assets(data, wanted_arch=arguments.arch)
    if arguments.explain:
        print(explain_selection(result))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
