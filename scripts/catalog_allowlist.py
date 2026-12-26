"""Deterministic catalog allowlist and publish planner.

Signing is bound to what is in git, never to what a build job produced:
an artifact may only be signed when its pkgbase, pkgname, version and arch
match ``packages/<pkgbase>/.SRCINFO`` exactly, its provides/conflicts/
replaces are a subset of what that .SRCINFO declares, it is not a downgrade
of (or a same-version rewrite of) the previously published package, and
every member of an updated split package is present.  Packages that left
the catalog are planned for ``repo-remove`` plus file pruning, even when
nothing new was built.  Artifact-declared ``replaces`` is never honoured
by removing anything: only absence from the catalog removes a package.

Published identity is ``(pkgname, arch)``, never pkgname alone: an ``any``
file and an ``x86_64`` file for one pkgname are different identities, so
deduplication must not prune the catalog-correct arch merely because the
versions tie.  A same-version artifact is only dropped as an unchanged
rebuild when arch *and* pkgbase both match the published file; an arch
change or a pkgbase rename at the same version is a real change that must
publish, and the expected final pkgbase always comes from the catalog,
not from the previously published file's stale ``.PKGINFO``.

There is no human review and no model in this decision path.  Every run
emits a machine-readable evidence bundle (catalog state, incoming and
previous artifact metadata with hashes, published status, the diff and
deterministic fix hints) so an LLM fallback, if one is ever invoked, can
diagnose from complete evidence instead of guessing.
"""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_retention import vercmp  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"^[A-Za-z0-9@._+-]+$")
# pkgver may not contain '-', ':' or '/'; epoch/pkgrel are numeric-led.
PKGVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~^]*$")
PKGREL = re.compile(r"^[0-9][0-9.]*$")
EPOCH = re.compile(r"^[0-9]+$")
# makepkg auto-generates soname provides (libfoo.so=1-64); those are the
# only provides an artifact may carry beyond the .SRCINFO declaration.
SONAME_PROVIDES = re.compile(r"^[A-Za-z0-9._+-]+\.so(\.[0-9]+)*(=[^ \t]+)?$")
RELATION_NAME = re.compile(r"^([A-Za-z0-9@._+-]+)([<>=].*)?$")
# .PKGINFO key -> .SRCINFO key ("conflict" is singular in .PKGINFO).
RELATIONS = {"provides": "provides", "conflict": "conflicts", "replaces": "replaces"}
REPO_ARCHES = {"x86_64", "any"}
# build-matrix.py emits this sentinel build job (which should-build.py
# immediately skips) when the only pending work is propagating a catalog
# deletion, so the publish job still runs with zero new packages.
SENTINEL_PKGBASE = "__catalog_deletion__"
EVIDENCE_SCHEMA = "arch-binary/publish-evidence/v1"


class AllowlistError(ValueError):
    """The git catalog itself is malformed; publishing must fail closed."""


def parse_srcinfo(text, source=".SRCINFO"):
    """Parse .SRCINFO into global attributes plus per-pkgname sections."""
    parsed = {"pkgbase": None, "global": {}, "packages": {}}
    section = parsed["global"]
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not key or not value:
            raise AllowlistError(f"{source}:{lineno}: malformed .SRCINFO line {line!r}")
        if key == "pkgbase":
            if parsed["pkgbase"] is not None or section is not parsed["global"]:
                raise AllowlistError(f"{source}:{lineno}: duplicate or misplaced pkgbase")
            parsed["pkgbase"] = value
            continue
        if key == "pkgname":
            if not NAME.fullmatch(value):
                raise AllowlistError(f"{source}:{lineno}: invalid pkgname {value!r}")
            if value in parsed["packages"]:
                raise AllowlistError(f"{source}:{lineno}: duplicate pkgname {value!r}")
            section = parsed["packages"][value] = {}
            continue
        section.setdefault(key, []).append(value)
    if not parsed["pkgbase"] or not NAME.fullmatch(parsed["pkgbase"]):
        raise AllowlistError(f"{source}: missing or invalid pkgbase")
    if not parsed["packages"]:
        raise AllowlistError(f"{source}: declares no pkgname")
    return parsed


def _scalar(parsed, pkgname, key):
    section = parsed["packages"].get(pkgname, {})
    values = section.get(key) or parsed["global"].get(key) or []
    return values[0] if values else None


def _values(parsed, pkgname, key, arch=None):
    """Union of global and per-package values, including arch variants.

    .SRCINFO per-package sections override globals for some fields, but
    for allowlist purposes the union is the safe reading: it never
    rejects a relation makepkg legitimately copied from either place,
    while anything in neither place is still rejected.
    """
    keys = [key]
    if arch:
        keys.append(f"{key}_{arch}")
    else:
        keys += [name for name in
                 list(parsed["global"]) + list(parsed["packages"].get(pkgname, {}))
                 if name.startswith(key + "_")]
    result = []
    for name in keys:
        for scope in (parsed["global"], parsed["packages"].get(pkgname, {})):
            for value in scope.get(name, []):
                if value not in result:
                    result.append(value)
    return result


def spec_for(parsed, pkgname, arch=None):
    """The exact identity one catalog pkgname is allowed to be signed as."""
    if pkgname not in parsed["packages"]:
        raise AllowlistError(f"{parsed['pkgbase']}: {pkgname!r} is not in .SRCINFO")
    epoch = _scalar(parsed, pkgname, "epoch")
    pkgver = _scalar(parsed, pkgname, "pkgver")
    pkgrel = _scalar(parsed, pkgname, "pkgrel")
    arches = _values(parsed, pkgname, "arch")
    if epoch is not None and not EPOCH.fullmatch(epoch):
        raise AllowlistError(f"{pkgname}: invalid epoch {epoch!r}")
    if not pkgver or not PKGVER.fullmatch(pkgver):
        raise AllowlistError(f"{pkgname}: missing or invalid pkgver {pkgver!r}")
    if not pkgrel or not PKGREL.fullmatch(pkgrel):
        raise AllowlistError(f"{pkgname}: missing or invalid pkgrel {pkgrel!r}")
    if not arches or any(not NAME.fullmatch(item) for item in arches):
        raise AllowlistError(f"{pkgname}: missing or invalid arch {arches!r}")
    version = f"{pkgver}-{pkgrel}"
    return {
        "pkgbase": parsed["pkgbase"],
        "pkgname": pkgname,
        "epoch": epoch,
        "pkgver": pkgver,
        "pkgrel": pkgrel,
        "version": f"{epoch}:{version}" if epoch else version,
        "arch": arches,
        "relations": {srcinfo_key: _values(parsed, pkgname, srcinfo_key, arch)
                      for srcinfo_key in RELATIONS.values()},
        "install": _scalar(parsed, pkgname, "install"),
        "changelog": _scalar(parsed, pkgname, "changelog"),
    }


def expected_filename(spec, arch):
    """makepkg artifact filename; the epoch is not part of it."""
    return f"{spec['pkgname']}-{spec['pkgver']}-{spec['pkgrel']}-{arch}.pkg.tar.zst"


def load_catalog(root=ROOT):
    """Read packages/*/.SRCINFO as the signing allowlist. Fails closed."""
    packages_dir = Path(root) / "packages"
    catalog = {"packages": {}, "pkgnames": {}}
    if not packages_dir.is_dir():
        raise AllowlistError(f"catalog directory is missing: {packages_dir}")
    for folder in sorted(packages_dir.iterdir()):
        if folder.is_symlink():
            raise AllowlistError(f"package directory symlinks are not allowed: {folder.name}")
        if not folder.is_dir():
            continue
        srcinfo = folder / ".SRCINFO"
        if not srcinfo.is_file() or srcinfo.is_symlink():
            raise AllowlistError(f"{folder.name}: .SRCINFO is required in the catalog")
        parsed = parse_srcinfo(srcinfo.read_text(encoding="utf-8"),
                               source=f"packages/{folder.name}/.SRCINFO")
        if parsed["pkgbase"] != folder.name:
            raise AllowlistError(
                f"{folder.name}: .SRCINFO pkgbase {parsed['pkgbase']!r} "
                "does not match the catalog directory")
        specs = {}
        for pkgname in parsed["packages"]:
            if pkgname in catalog["pkgnames"]:
                raise AllowlistError(
                    f"pkgname {pkgname!r} is declared by both "
                    f"{catalog['pkgnames'][pkgname]} and {folder.name}")
            spec = spec_for(parsed, pkgname)
            if not REPO_ARCHES.intersection(spec["arch"]):
                raise AllowlistError(
                    f"{pkgname}: arch {spec['arch']} contains neither x86_64 nor any; "
                    "this repository cannot publish it")
            specs[pkgname] = spec
            catalog["pkgnames"][pkgname] = folder.name
        catalog["packages"][folder.name] = {
            "pkgbase": folder.name, "parsed": parsed, "pkgnames": specs}
    return catalog


def catalog_summary(catalog):
    return {
        pkgbase: {
            pkgname: {"version": spec["version"], "arch": spec["arch"],
                      "relations": spec["relations"]}
            for pkgname, spec in sorted(entry["pkgnames"].items())
        }
        for pkgbase, entry in sorted(catalog["packages"].items())
    }


def parse_pkginfo(text):
    metadata = {}
    for line in text.splitlines():
        key, separator, value = line.partition(" = ")
        if separator and key.strip():
            metadata.setdefault(key.strip(), []).append(value.strip())
    return metadata


def relation_extras(allowed, artifact_relations):
    """Artifact provides/conflicts/replaces beyond the .SRCINFO declaration."""
    extras = {}
    for pkginfo_key, srcinfo_key in RELATIONS.items():
        allowed_values = set(allowed.get(srcinfo_key, []))
        extra = []
        for value in artifact_relations.get(pkginfo_key, []):
            if value in allowed_values:
                continue
            if pkginfo_key == "provides" and SONAME_PROVIDES.fullmatch(value):
                continue  # makepkg-generated soname provides
            extra.append(value)
        if extra:
            extras[srcinfo_key] = extra
    return extras


def artifact_relations(metadata):
    return {key: list(metadata.get(key, [])) for key in RELATIONS}


def normalize_artifact(path, metadata, sha256):
    """Normalize one artifact record; raises ValueError when malformed."""
    record = {"path": str(path), "filename": Path(path).name, "sha256": sha256}
    for field, key in (("pkgbase", "pkgbase"), ("pkgname", "pkgname"),
                       ("version", "pkgver"), ("arch", "arch")):
        values = metadata.get(key, [])
        if len(values) != 1 or not values[0]:
            raise ValueError(f"{record['filename']}: .PKGINFO must declare exactly one {key}")
        record[field] = values[0]
    if not NAME.fullmatch(record["pkgbase"]) or not NAME.fullmatch(record["pkgname"]):
        raise ValueError(f"{record['filename']}: invalid pkgbase/pkgname in .PKGINFO")
    record["relations"] = artifact_relations(metadata)
    return record


def deletion_pending(status_entries, catalog):
    """Published status entries that no longer match the catalog.

    That is a package that left the catalog, or a pkgname whose pkgbase
    was renamed/moved: either way a publish run is pending (the sentinel
    build job), so the deletion or the rename actually propagates
    instead of the published status disagreeing with git forever.
    """
    stale = []
    for entry in status_entries or []:
        name, pkgbase = entry.get("name"), entry.get("pkgbase")
        if catalog["pkgnames"].get(name) != pkgbase:
            stale.append({"name": name, "pkgbase": pkgbase,
                          "version": entry.get("version")})
    return stale


def _error(errors, code, message, fix, **context):
    errors.append({"code": code, "message": message, "fix": fix, **context})


def plan_publish(catalog, incoming, previous, status_entries=None, gather_errors=()):
    """Pure deterministic publish decision. See module docstring."""
    errors = [{"code": "gather_error", "message": message,
               "fix": "rebuild the artifact; a package that cannot be read "
                      "or hashed is never signed"}
              for message in gather_errors]
    warnings = []
    for record in list(incoming) + list(previous):
        if any(char in record["path"] for char in "\t\n"):
            _error(errors, "unsafe_path",
                   f"artifact path contains a tab or newline: {record['path']!r}",
                   "rename the artifact path; publish tooling is line-oriented",
                   path=record["path"])

    # --- incoming artifacts against the git allowlist -------------------
    # Identity is (pkgname, arch): the same pkgname for two arches is two
    # identities, not a duplicate; only a repeated identity is ambiguous.
    seen_identities, seen_files = {}, {}
    updated_bases = set()
    for record in incoming:
        name, base = record["pkgname"], record["pkgbase"]
        identity = (name, record["arch"])
        if identity in seen_identities:
            _error(errors, "duplicate_pkgname",
                   f"two incoming artifacts declare pkgname {name} "
                   f"for arch {record['arch']}",
                   "build each (pkgname, arch) once; duplicates make "
                   "signing ambiguous",
                   pkgname=name, arch=record["arch"],
                   paths=[seen_identities[identity], record["path"]])
        seen_identities[identity] = record["path"]
        if record["filename"] in seen_files:
            _error(errors, "duplicate_filename",
                   f"two incoming artifacts share filename {record['filename']}",
                   "build each artifact once; same-filename artifacts clobber each other",
                   filename=record["filename"],
                   paths=[seen_files[record["filename"]], record["path"]])
        seen_files[record["filename"]] = record["path"]
        entry = catalog["packages"].get(base)
        if entry is None:
            _error(errors, "extra_pkgbase",
                   f"incoming {record['filename']} has pkgbase {base}, "
                   "which is not in the git catalog",
                   "add the package to packages/ in git (with .SRCINFO) or "
                   "stop the build emitting it; unsigned extras are never signed",
                   pkgbase=base, pkgname=name, filename=record["filename"])
            continue
        updated_bases.add(base)
        if name not in entry["pkgnames"]:
            _error(errors, "extra_pkgname",
                   f"incoming {record['filename']} declares pkgname {name}, "
                   f"which packages/{base}/.SRCINFO does not declare "
                   f"(declared: {sorted(entry['pkgnames'])})",
                   "declare the split member in the recipe and regenerate "
                   ".SRCINFO, or stop the build emitting it",
                   pkgbase=base, pkgname=name, filename=record["filename"])
            continue
        spec = spec_for(entry["parsed"], name, arch=record["arch"])
        if record["version"] != spec["version"]:
            _error(errors, "version_not_in_catalog",
                   f"{name} artifact version {record['version']} != "
                   f".SRCINFO version {spec['version']}",
                   "regenerate .SRCINFO from the recipe (makepkg --printsrcinfo) "
                   "so git and the artifact agree before signing",
                   pkgname=name, artifact_version=record["version"],
                   catalog_version=spec["version"])
        if record["arch"] not in spec["arch"] or record["arch"] not in REPO_ARCHES:
            _error(errors, "arch_not_in_catalog",
                   f"{name} artifact arch {record['arch']} is not in "
                   f".SRCINFO arch {spec['arch']} for this repository",
                   "build for an arch the recipe declares (x86_64 or any)",
                   pkgname=name, artifact_arch=record["arch"],
                   catalog_arch=spec["arch"])
        wanted = expected_filename(spec, record["arch"])
        if record["filename"] != wanted:
            _error(errors, "filename_mismatch",
                   f"artifact filename {record['filename']} != expected {wanted}",
                   "publish the artifact under its makepkg filename",
                   pkgname=name, filename=record["filename"], expected=wanted)
        extras = relation_extras(spec["relations"], record["relations"])
        if extras:
            _error(errors, "undeclared_relations",
                   f"{name} declares provides/conflicts/replaces that "
                   f"packages/{base}/.SRCINFO does not: {extras}",
                   "declare them in the recipe and regenerate .SRCINFO if "
                   "they are intended; artifact-only relations (e.g. "
                   "replaces=(pacman)) are never signed",
                   pkgname=name, extras=extras, declared=spec["relations"])
        for key in ("conflict", "replaces"):
            for value in record["relations"].get(key, []):
                match = RELATION_NAME.match(value)
                if match and match.group(1) == name:
                    _error(errors, "self_relation",
                           f"{name} declares {key} on itself: {value}",
                           "remove the self-referential relation from the recipe",
                           pkgname=name, relation=value)
        for value in record["relations"].get("replaces", []):
            match = RELATION_NAME.match(value)
            if match and match.group(1) in catalog["pkgnames"]:
                warnings.append({
                    "code": "replaces_still_in_catalog",
                    "message": f"{name} replaces {match.group(1)}, which is still "
                               "in the catalog; the replaces is not honoured by "
                               "removing it (only catalog deletion removes)",
                    "pkgname": name, "replaces": match.group(1)})
    for base in sorted(updated_bases):
        declared = set(catalog["packages"][base]["pkgnames"])
        present = {record["pkgname"] for record in incoming
                   if record["pkgbase"] == base}
        missing = sorted(declared - present)
        if missing:
            _error(errors, "incomplete_split_package",
                   f"pkgbase {base} was rebuilt but split member(s) "
                   f"{missing} are missing from the incoming artifacts",
                   "publish every pkgname the .SRCINFO declares, or remove "
                   "the member from the recipe/.SRCINFO so deletion "
                   "propagation removes it deliberately",
                   pkgbase=base, missing=missing)

    # --- previously published state --------------------------------------
    # Keyed by (pkgname, arch): deduplicating by pkgname alone made an
    # any/x86_64 pair at the same version keep whichever path sorted
    # first and prune the other -- deleting the catalog-correct file.
    # Only a repeated identity is a duplicate worth pruning here; a
    # stale-arch identity is pruned later, once it is known whether a
    # catalog-arch replacement exists.
    previous_by_identity = {}
    delete_files = []
    for record in sorted(previous, key=lambda item: item["path"]):
        identity = (record["pkgname"], record["arch"])
        current = previous_by_identity.get(identity)
        if current is None:
            previous_by_identity[identity] = record
            continue
        keep, drop = (record, current) if vercmp(record["version"],
                                                 current["version"]) > 0 \
            else (current, record)
        previous_by_identity[identity] = keep
        delete_files.append(drop["path"])
        warnings.append({
            "code": "duplicate_previous",
            "message": f"previously published {record['pkgname']} "
                       f"({record['arch']}) had two files; keeping "
                       f"{keep['filename']} ({keep['version']}), pruning "
                       f"{drop['filename']} ({drop['version']})",
            "pkgname": record["pkgname"], "arch": record["arch"]})
    previous_by_name = {}
    for (name, _arch), record in sorted(previous_by_identity.items()):
        previous_by_name.setdefault(name, []).append(record)
    status_by_name = {}
    status_by_identity = {}
    for entry in status_entries or []:
        if entry.get("name"):
            status_by_name[entry["name"]] = entry
            status_by_identity[(entry["name"], entry.get("arch"))] = entry
    for (name, arch), entry in sorted(
            status_by_identity.items(),
            key=lambda item: (item[0][0], item[0][1] or "")):
        if arch:
            restored = previous_by_identity.get((name, arch))
        else:
            # Status entries without an arch match any published arch
            # at that version; only warn when none of them agrees.
            candidates = previous_by_name.get(name, [])
            restored = next(
                (item for item in candidates
                 if item["version"] == entry.get("version")), None)
            if restored is None:
                for item in candidates:
                    if restored is None or vercmp(
                            item["version"], restored["version"]) > 0:
                        restored = item
        if restored is not None and entry.get("version") != restored["version"]:
            warnings.append({
                "code": "status_disagrees_with_signed_db",
                "message": f"status.json says {name} {entry.get('version')} but "
                           f"the signature-verified restored package is "
                           f"{restored['version']}; the signed state wins and "
                           "status.json will be regenerated",
                "pkgname": name, "status_version": entry.get("version"),
                "published_version": restored["version"]})
        catalog_pkgbase = catalog["pkgnames"].get(name)
        if catalog_pkgbase is not None and \
                entry.get("pkgbase") != catalog_pkgbase:
            warnings.append({
                "code": "status_pkgbase_mismatch",
                "message": f"status.json says {name} belongs to pkgbase "
                           f"{entry.get('pkgbase')} but the catalog binds "
                           f"it to {catalog_pkgbase}; the catalog pkgbase "
                           "wins and status.json will be regenerated",
                "pkgname": name, "status_pkgbase": entry.get("pkgbase"),
                "catalog_pkgbase": catalog_pkgbase})

    # --- downgrade / same-version-rewrite guard --------------------------
    for record in incoming:
        name = record["pkgname"]
        restored_identities = previous_by_name.get(name, [])
        # The drop decision is per (pkgname, arch) identity; the
        # downgrade decision is per pkgname, against the newest
        # published version on any arch, so switching arch cannot
        # smuggle a downgrade past the guard.
        restored = previous_by_identity.get((name, record["arch"]))
        newest = None
        for item in restored_identities:
            if newest is None or vercmp(item["version"],
                                        newest["version"]) > 0:
                newest = item
        if newest is not None:
            if vercmp(record["version"], newest["version"]) < 0:
                _error(errors, "downgrade",
                       f"{name} {record['version']} would downgrade the "
                       f"published {newest['version']} ({newest['arch']})",
                       "raise pkgver/pkgrel (or add an epoch) in the recipe "
                       "and .SRCINFO; versions in this repository only go up",
                       pkgname=name, artifact_version=record["version"],
                       published_version=newest["version"],
                       published_arch=newest["arch"])
            elif restored is not None and \
                    vercmp(record["version"], restored["version"]) == 0:
                if restored["pkgbase"] != record["pkgbase"]:
                    # Same version, same arch, different pkgbase: the
                    # pkgbase was renamed/moved in the catalog. That is
                    # a real change, not an unchanged rebuild -- dropping
                    # it (as a pkgname-only check did) meant the rename
                    # never propagated. Publish it so the signed file
                    # and status carry the catalog pkgbase.
                    warnings.append({
                        "code": "pkgbase_rename_same_version",
                        "message": f"{name} {record['version']} was "
                                   f"published under pkgbase "
                                   f"{restored['pkgbase']} and the catalog "
                                   f"now binds it to {record['pkgbase']}; "
                                   "publishing the same-version artifact "
                                   "so the pkgbase rename propagates",
                        "pkgname": name, "version": record["version"],
                        "published_pkgbase": restored["pkgbase"],
                        "catalog_pkgbase": record["pkgbase"]})
                else:
                    # Same version, arch and pkgbase already published:
                    # never clobber it in place, but do not reject the
                    # whole publish either -- non-reproducible rebuilds
                    # of unchanged recipes would otherwise block every
                    # unrelated package forever. Drop the incoming copy,
                    # keep the signed published file, and warn loudly if
                    # the content actually changed.
                    record["_drop_same_version"] = True
                    if record["sha256"] != restored["sha256"]:
                        warnings.append({
                            "code": "same_version_different_content",
                            "message": f"{name} {record['version']} was already "
                                       "published with different content "
                                       f"(published sha256 {restored['sha256']}, "
                                       f"incoming sha256 {record['sha256']}); "
                                       "keeping the published file -- bump "
                                       "pkgrel in the recipe and regenerate "
                                       ".SRCINFO to ship changed content",
                            "pkgname": name, "version": record["version"],
                            "published_sha256": restored["sha256"],
                            "incoming_sha256": record["sha256"]})
            elif restored is None and any(
                    vercmp(record["version"], item["version"]) == 0
                    for item in restored_identities):
                # Same version on a different arch: an arch change, not
                # an unchanged rebuild. Keep it; the stale-arch file is
                # pruned below once this replacement is in the plan.
                warnings.append({
                    "code": "arch_change_same_version",
                    "message": f"{name} {record['version']} was published "
                               f"for arch "
                               f"{sorted({item['arch'] for item in restored_identities})} "
                               f"and is now built for {record['arch']}; "
                               "publishing it so the arch change propagates",
                    "pkgname": name, "version": record["version"],
                    "published_arches": sorted(
                        {item["arch"] for item in restored_identities}),
                    "artifact_arch": record["arch"]})
        else:
            status = status_by_name.get(name)
            if status is not None and status.get("version") and \
                    vercmp(record["version"], status["version"]) < 0:
                _error(errors, "downgrade_vs_status",
                       f"{name} {record['version']} is older than the "
                       f"published status version {status['version']} and "
                       "no restored package exists to compare against",
                       "raise pkgver/pkgrel (or add an epoch); if status.json "
                       "is stale, republish once so it is regenerated from "
                       "the signed database",
                       pkgname=name, artifact_version=record["version"],
                       status_version=status["version"])

    incoming = [r for r in incoming if not r.pop("_drop_same_version", False)]

    # --- deletion propagation ---------------------------------------------
    # repo-remove is by pkgname (once, however many arches were
    # published); file pruning is per (pkgname, arch) identity.
    remove_names = sorted(name for name in previous_by_name
                          if name not in catalog["pkgnames"])
    incoming_by_name = {}
    for record in incoming:
        incoming_by_name.setdefault(record["pkgname"], []).append(record)

    def catalog_arches(name):
        pkgbase = catalog["pkgnames"].get(name)
        if pkgbase is None:
            return []
        return catalog["packages"][pkgbase]["pkgnames"][name]["arch"]

    for (name, arch), record in sorted(previous_by_identity.items()):
        if name in remove_names:
            if record["path"] not in delete_files:
                delete_files.append(record["path"])
            continue
        if arch in catalog_arches(name):
            continue
        # Stale-arch identity (the catalog moved this pkgname to another
        # arch). Prune it only when a catalog-arch replacement exists --
        # an incoming artifact or an already-published correct-arch
        # file. A sole stale-arch file is kept until its replacement is
        # built; deleting it would remove the package from the repo.
        replaced = any(item["arch"] in catalog_arches(name)
                       for item in incoming_by_name.get(name, [])) or \
            any(item["arch"] in catalog_arches(name)
                for item in previous_by_name.get(name, []))
        if replaced and record["path"] not in delete_files:
            delete_files.append(record["path"])
            warnings.append({
                "code": "stale_arch_pruned",
                "message": f"previously published {name} {record['version']} "
                           f"for arch {arch} is not in the catalog arch "
                           f"{catalog_arches(name)} and a catalog-arch "
                           "replacement exists; pruning the stale-arch "
                           "file and keeping the correct-arch file",
                "pkgname": name, "arch": arch,
                "catalog_arch": catalog_arches(name),
                "path": record["path"]})
    # --- expected final state ---------------------------------------------
    # One entry per pkgname (the repository database's view), with the
    # pkgbase taken from the catalog -- never from a previously
    # published file, whose .PKGINFO still carries the old pkgbase
    # after a rename and would make the rename look already-propagated.
    final = {}
    for name in sorted((set(previous_by_name) - set(remove_names))
                       | set(incoming_by_name)):
        if name in incoming_by_name:
            candidates = incoming_by_name[name]
        else:
            candidates = [item for item in previous_by_name.get(name, [])
                          if item["path"] not in delete_files]
        chosen = None
        for item in candidates:
            if chosen is None:
                chosen = item
                continue
            # Prefer a catalog arch, then the newest version, then
            # x86_64 over any (the arch repo-add leaves in the db when
            # both identities are published).
            item_rank = (item["arch"] in catalog_arches(name),
                         item["arch"] == "x86_64")
            chosen_rank = (chosen["arch"] in catalog_arches(name),
                           chosen["arch"] == "x86_64")
            order = vercmp(item["version"], chosen["version"])
            if (item_rank[0], order, item_rank[1]) > \
                    (chosen_rank[0], 0, chosen_rank[1]):
                chosen = item
        if chosen is not None:
            final[name] = {
                "name": name,
                "pkgbase": catalog["pkgnames"].get(name, chosen["pkgbase"]),
                "version": chosen["version"]}
    status_set = {(entry.get("name"), entry.get("pkgbase"), entry.get("version"))
                  for entry in status_entries or []}
    final_set = {(item["name"], item["pkgbase"], item["version"])
                 for item in final.values()}
    status_refresh = status_set != final_set and bool(final or status_set)
    if status_entries is None and (previous or incoming):
        status_refresh = True

    if errors:
        decision = "reject"
    elif incoming or remove_names or delete_files or status_refresh:
        decision = "publish"
    else:
        decision = "noop"
    return {
        "schema": EVIDENCE_SCHEMA,
        "decision": decision,
        "errors": errors,
        "warnings": warnings,
        "catalog": catalog_summary(catalog),
        "incoming": incoming,
        "previous": previous,
        "status": status_entries,
        "deletions": {"remove_names": remove_names,
                      "delete_files": sorted(delete_files)},
        "final_expected": [final[name] for name in sorted(final)],
        "status_refresh": status_refresh,
        "fix_hints": sorted({error["fix"] for error in errors}),
    }


def evidence_text(plan):
    return ("EVIDENCE_BUNDLE_BEGIN\n"
            + json.dumps(plan, indent=2, sort_keys=True)
            + "\nEVIDENCE_BUNDLE_END")


def _read_artifact(path):
    info = subprocess.run(["bsdtar", "-xOf", str(path), ".PKGINFO"],
                          check=True, capture_output=True, text=True).stdout
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return normalize_artifact(path, parse_pkginfo(info), digest)


def _gather(paths):
    records, errors = [], []
    for path in paths:
        try:
            records.append(_read_artifact(path))
        except Exception as error:  # unreadable artifact: fail closed
            errors.append(f"{Path(path).name}: could not read .PKGINFO ({error})")
    return records, errors


def plan_from_disk(root, incoming_dir, repo_dir, status_path):
    catalog = load_catalog(root)
    incoming, incoming_errors = _gather(
        sorted(Path(incoming_dir).rglob("*.pkg.tar.zst"))
        if Path(incoming_dir).is_dir() else [])
    previous, previous_errors = _gather(
        sorted(Path(repo_dir).glob("*.pkg.tar.zst"))
        if Path(repo_dir).is_dir() else [])
    status_entries = None
    if status_path and Path(status_path).is_file():
        try:
            payload = json.loads(Path(status_path).read_text(encoding="utf-8"))
            status_entries = payload.get("packages", [])
            if not isinstance(status_entries, list):
                raise ValueError("status.json packages is not a list")
        except (OSError, ValueError) as error:
            incoming_errors.append(f"status.json is unreadable ({error}); "
                                   "refusing to guess the published state")
            status_entries = []
    return plan_publish(catalog, incoming, previous, status_entries,
                        gather_errors=incoming_errors + previous_errors)


def _option(argv, name, default=None):
    if name in argv:
        index = argv.index(name)
        if index + 1 >= len(argv):
            raise SystemExit(f"usage: catalog_allowlist.py plan {name} VALUE")
        return argv[index + 1]
    return default


def shell_lines(plan, field):
    """Line-oriented plan fields for publish-repository.sh."""
    if field == "decision":
        return [plan["decision"]]
    if field == "remove_names":
        return plan["deletions"]["remove_names"]
    if field == "delete_files":
        return plan["deletions"]["delete_files"]
    if field == "incoming_paths":
        return [record["path"] for record in plan["incoming"]]
    if field == "incoming_groups":
        groups = {}
        for record in plan["incoming"]:
            groups.setdefault(record["pkgbase"], []).append(record["path"])
        return ["\t".join([pkgbase] + sorted(paths))
                for pkgbase, paths in sorted(groups.items())]
    raise SystemExit(f"unknown plan field: {field}")


def main(argv):
    if len(argv) >= 2 and argv[1] == "shell-lines":
        if len(argv) != 4:
            raise SystemExit("usage: catalog_allowlist.py shell-lines PLAN_JSON FIELD")
        plan = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
        for line in shell_lines(plan, argv[3]):
            print(line)
        return 0
    if len(argv) < 2 or argv[1] != "plan":
        raise SystemExit(
            "usage: catalog_allowlist.py plan --root DIR --incoming-dir DIR "
            "--repo-dir DIR [--status FILE] [--out FILE] [--evidence-out FILE]")
    root = Path(_option(argv, "--root", str(ROOT)))
    try:
        plan = plan_from_disk(
            root,
            _option(argv, "--incoming-dir", str(root / "incoming")),
            _option(argv, "--repo-dir", str(root / "repository")),
            _option(argv, "--status", str(root / "status.json")))
    except (AllowlistError, OSError) as error:
        plan = {
            "schema": EVIDENCE_SCHEMA, "decision": "reject",
            "errors": [{"code": "catalog_error", "message": str(error),
                        "fix": "fix packages/*/.SRCINFO in git so the catalog "
                               "allowlist parses; nothing is signed against "
                               "a malformed catalog"}],
            "warnings": [], "catalog": {}, "incoming": [], "previous": [],
            "status": None,
            "deletions": {"remove_names": [], "delete_files": []},
            "final_expected": [], "status_refresh": False,
            "fix_hints": ["fix the catalog .SRCINFO named in the error"],
        }
    print(evidence_text(plan))
    for option in ("--out", "--evidence-out"):
        target = _option(argv, option)
        if target:
            Path(target).write_text(
                json.dumps(plan, indent=2, sort_keys=True) + "\n",
                encoding="utf-8")
    if plan["decision"] == "reject":
        for error in plan["errors"]:
            print(f"publish rejected [{error['code']}]: {error['message']}",
                  file=sys.stderr)
        return 3
    print(f"publish plan: {plan['decision']} "
          f"({len(plan['incoming'])} incoming, "
          f"{len(plan['deletions']['remove_names'])} deletion(s))",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
