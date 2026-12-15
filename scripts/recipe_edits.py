#!/usr/bin/env python3
"""Small, exact edits to a PKGBUILD and its .SRCINFO.

Extracted so the repair path (`repair-build-failure.py`) and the refresh path
(`sync-aur.py` re-applying recorded repairs) change recipes the same way, byte
for byte.
"""
import re

OPTIONS_LINE = re.compile(r"(?m)^options=\((.*)\)[ \t]*$")
MAKEDEPENDS_LINE = re.compile(r"(?m)^makedepends=\((.*)\)[ \t]*$")
ARCH_LINE = re.compile(r"(?m)^arch=\([^\n]*\)$")
PKGREL_LINE = re.compile(r"(?m)^pkgrel=[^\n]*$")


def _bare(item):
    return item.strip("'\"")


def add_build_option(pkgbuild, option):
    """Add an option to the PKGBUILD options array, returning (text, changed)."""
    match = OPTIONS_LINE.search(pkgbuild)
    if match:
        items = match.group(1).split()
        if any(_bare(item) == option for item in items):
            return pkgbuild, False
        quoted = any(item.startswith(("'", '"')) for item in items) or not items
        rendered = f"'{option}'" if quoted else option
        replacement = f"options=({' '.join(items + [rendered])})"
        return pkgbuild[: match.start()] + replacement + pkgbuild[match.end() :], True
    for anchor in (ARCH_LINE, PKGREL_LINE):
        match = anchor.search(pkgbuild)
        if match:
            insertion = f"\noptions=('{option}')"
            return pkgbuild[: match.end()] + insertion + pkgbuild[match.end() :], True
    raise ValueError("PKGBUILD has no arch= or pkgrel= line to anchor an options array")


def add_makedepend(pkgbuild, package):
    """Append a build dependency, creating the array when the recipe has none."""
    match = MAKEDEPENDS_LINE.search(pkgbuild)
    if match:
        items = match.group(1).split()
        if any(_bare(item) == package for item in items):
            return pkgbuild, False
        quoted = any(item.startswith(("'", '"')) for item in items) or not items
        rendered = f"'{package}'" if quoted else package
        replacement = f"makedepends=({' '.join(items + [rendered])})"
        return pkgbuild[: match.start()] + replacement + pkgbuild[match.end() :], True
    for anchor in (ARCH_LINE, PKGREL_LINE):
        match = anchor.search(pkgbuild)
        if match:
            insertion = f"\nmakedepends=('{package}')"
            return pkgbuild[: match.end()] + insertion + pkgbuild[match.end() :], True
    raise ValueError("PKGBUILD has no arch= or pkgrel= line to anchor makedepends")


def add_srcinfo_makedepend(srcinfo, package):
    if any(line.strip() == f"makedepends = {package}" for line in srcinfo.splitlines()):
        return srcinfo, False
    match = re.search(r"(?m)^\tarch = [^\n]*$", srcinfo)
    if not match:
        raise ValueError(".SRCINFO has no arch field to anchor makedepends")
    return srcinfo[: match.end()] + f"\n\tmakedepends = {package}" + srcinfo[match.end() :], True


def add_srcinfo_option(srcinfo, option):
    """Keep .SRCINFO in step with the PKGBUILD options array."""
    field = f"\toptions = {option}"
    if any(line.strip() == f"options = {option}" for line in srcinfo.splitlines()):
        return srcinfo, False
    match = re.search(r"(?m)^\tarch = [^\n]*$", srcinfo)
    if not match:
        raise ValueError(".SRCINFO has no arch field to anchor options")
    return srcinfo[: match.end()] + "\n" + field + srcinfo[match.end() :], True
