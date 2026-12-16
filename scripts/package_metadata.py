#!/usr/bin/env python3
"""Deterministic provenance for catalogued packages.

The build method is a property of the recipe, never of the package name: a
recipe that defines build/prepare/check functions or build-time dependencies is
compiled here, everything else repackages an upstream artifact.
"""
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
# `prepare()` alone does not prove a source build: a -bin repack uses it to unpack
# the vendor archive. Only count it when the recipe does not call itself a repack.
PREPARE_FUNCTION = "prepare"
DECLARED_REPACK = re.compile(r"(?m)^pkgname=.*-bin\b")


def strip_comment_lines(pkgbuild):
    return "\n".join(line for line in pkgbuild.splitlines() if not line.lstrip().startswith("#"))


def detect_build_method(pkgbuild):
    """Classify a recipe by what it does, not by its package name."""
    text = strip_comment_lines(pkgbuild)
    functions = BUILD_FUNCTIONS
    if not DECLARED_REPACK.search(text):
        functions = BUILD_FUNCTIONS + (PREPARE_FUNCTION,)
    if any(re.search(rf"(?m)^{name}\s*\(\s*\)\s*\{{", text) for name in functions):
        return "source_build"
    # makedepends alone proves nothing: repackaging upstream binaries still needs
    # binutils/libarchive to unpack them, so only build-phase functions count.
    return "upstream_binary"


def detect_source_origin(acquisition, default="unknown"):
    origin = ACQUISITION_METHOD.get(acquisition, (None, default))[1]
    return origin if origin in SOURCE_ORIGINS else default


def resolve_provenance(data, pkgbuild):
    """Return the recorded build_method and source_origin, validating anything declared."""
    acquisition = data.get("acquisition", "custom")
    build_method = data.get("build_method")
    source_origin = data.get("source_origin")
    if build_method is None:
        build_method = ACQUISITION_METHOD.get(acquisition, (None, None))[0] or detect_build_method(pkgbuild)
    if build_method not in BUILD_METHODS:
        raise ValueError(f"unsupported build_method {build_method!r}; expected one of {', '.join(BUILD_METHODS)}")
    if source_origin is None:
        source_origin = detect_source_origin(acquisition)
    if source_origin not in SOURCE_ORIGINS:
        raise ValueError(f"unsupported source_origin {source_origin!r}; expected one of {', '.join(SOURCE_ORIGINS)}")
    expected = ACQUISITION_METHOD.get(acquisition, (None, None))[0]
    if expected and expected != build_method:
        raise ValueError(f"build_method {build_method!r} contradicts acquisition {acquisition!r} ({expected})")
    return build_method, source_origin


def enforce_naming(build_method, pkgbase):
    """-bin marks an upstream binary repack; a source build keeps its real name."""
    if build_method not in BUILD_METHODS:
        raise ValueError(f"unsupported build_method {build_method!r}")
    if build_method == "upstream_binary" and not pkgbase.endswith("-bin"):
        raise ValueError(f"{pkgbase}: upstream binary packages must end in -bin")


def provenance_toml_lines(build_method, source_origin):
    if build_method not in BUILD_METHODS or source_origin not in SOURCE_ORIGINS:
        raise ValueError("invalid provenance")
    return [f'build_method = "{build_method}"', f'source_origin = "{source_origin}"']
