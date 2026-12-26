"""Classify a generic upstream Linux archive and render a -bin recipe for it.

Pure functions only: the caller lists the archive members with bsdtar and passes
them in, which keeps this testable and free of subprocess handling.
"""
import posixpath
import re

FHS_ROOTS = {"usr", "etc", "opt", "var", "lib", "lib64", "bin", "sbin"}
# A top-level bin/lib/share tree is a portable prefix, not an FHS root:
# only these roots mean "extract straight into $pkgdir".
FHS_TRIGGER_ROOTS = {"usr", "etc", "opt", "var"}
WRAPPER_HINTS = ("wrapper", "launcher", "start", "run")
LAUNCHER_UNSAFE = ("chrome-sandbox", "chrome_crashpad_handler", "crashpad_handler",
                   "chromedriver", "install.sh", "uninstall.sh")
LAUNCHER_NON_EXECUTABLE = {"license", "licence", "copying", "copyright", "readme",
                           "authors", "contributors", "changelog", "changes",
                           "history", "makefile", "notice", "todo", "install",
                           "uninstall"}
PKGNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._+-]{0,63}$")
PKGVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+]{0,99}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# ~ and @ are legit in upstream asset names (foo_1.0~rc1_amd64.deb,
# foo@1.0-linux.tar.gz) and shell-safe in the quoted positions the
# renderer puts a source name in.
SOURCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+@~-]{0,199}$")
# Archive member names reach a generated PKGBUILD. Anything that could break
# out of shell quoting (or a .SRCINFO line) is rejected at classification;
# the renderer additionally quotes every archive-derived path.
SHELL_DANGEROUS = re.compile(r"[\x00-\x1f\x7f$`\"'\\]")


def _basename(path):
    return posixpath.basename(path.rstrip("/"))


def classify_layout(members):
    """Describe how a generic archive is laid out, without extracting it."""
    paths = [posixpath.normpath(m.removeprefix("./")).rstrip("/") for m in members]
    paths = [p for p in paths if p and p != "."]
    if not paths:
        raise ValueError("archive listing is empty")
    for path in paths:
        if path.startswith("/") or ".." in path.split("/"):
            raise ValueError(f"unsafe archive member path: {path}")
        if SHELL_DANGEROUS.search(path):
            raise ValueError(f"unsafe archive member name (shell metacharacters): {path!r}")

    roots = {path.split("/")[0] for path in paths}
    single_root = len(roots) == 1 and all("/" in path or path in roots for path in paths)
    prefix = next(iter(roots)) + "/" if single_root else ""
    inner = [path[len(prefix):] for path in paths if path.startswith(prefix) or not prefix]
    inner = [path for path in inner if path]
    if not inner:
        raise ValueError("archive listing has no payload members")

    top_level = sorted({path.split("/")[0] for path in inner})
    # Strip exactly the wrapper root, and only when there is one: an archive
    # rooted at usr/ (or with usr/ + etc/ at the top) must keep usr/, while
    # wrapper/usr/... strips the wrapper. Classify on the paths as they will
    # be installed after that strip.
    root_name = prefix.rstrip("/")
    strip_components = 1 if single_root and root_name not in FHS_ROOTS else 0
    installed = inner if strip_components else paths
    installed_top = {path.split("/")[0] for path in installed}
    portable = any("/" not in path for path in installed)
    # usr/bin/... is FHS even when a README sits beside it; a bare bin/lib
    # prefix is portable, not FHS.
    fhs_layout = any(name in FHS_TRIGGER_ROOTS for name in installed_top) and (
        not portable or "usr" in installed_top)
    if fhs_layout:
        portable = False
    executables = [path for path in inner
                   if "/" not in path and "." not in _basename(path)]
    wrappers = [path for path in executables
                if any(hint in _basename(path).lower() for hint in WRAPPER_HINTS)]
    desktop_entries = [path for path in inner if path.endswith(".desktop")]
    icons = [path for path in inner
             if path.lower().endswith((".png", ".svg"))
             and ("icon" in path.lower() or "logo" in path.lower() or "/apps/" in path)]
    return {
        "member_count": len(inner),
        "single_root": single_root,
        "root_prefix": prefix,
        "strip_components": strip_components,
        "fhs_layout": bool(fhs_layout),
        "portable": portable,
        "top_level": top_level[:20],
        "executables": executables[:20],
        "wrappers": wrappers[:5],
        "desktop_entries": desktop_entries[:5],
        "icons": icons[:5],
        "has_sandbox": any(_basename(path) == "chrome-sandbox" for path in inner),
        "looks_like_browser": any(_basename(path) in {"chrome", "chromium", "chrome-wrapper"} for path in inner),
    }


def choose_launcher(layout, pkgbase):
    """Pick the binary a user should get as a command.

    An exact name match wins over any wrapper hint; wrappers beat other
    executables; helpers and documentation files are never the launcher.
    The command name always comes from the (validated) pkgbase, never from
    an archive member name.
    """
    if not PKGNAME.fullmatch(str(pkgbase)):
        raise ValueError(f"invalid pkgbase: {pkgbase!r}")
    name = pkgbase.removesuffix("-bin")
    if not PKGNAME.fullmatch(name):
        raise ValueError(f"invalid launcher name derived from pkgbase: {pkgbase!r}")

    def usable(path):
        base = _basename(str(path))
        return (base not in LAUNCHER_UNSAFE
                and base.lower() not in LAUNCHER_NON_EXECUTABLE
                and not SHELL_DANGEROUS.search(str(path)))

    executables = [path for path in layout.get("executables") or [] if usable(path)]
    wrappers = [path for path in layout.get("wrappers") or [] if usable(path)]
    if not executables and not wrappers:
        return None
    exact = [path for path in executables if _basename(path) == name]
    entry = (exact or wrappers or sorted(executables, key=lambda p: (_basename(p), p)))[0]
    return {"name": name, "target": f"/opt/{pkgbase}/{_basename(entry)}", "entry": _basename(entry)}


def render_desktop_entry(pkgbase, launcher, icon_name=""):
    if not PKGNAME.fullmatch(str(pkgbase)):
        raise ValueError(f"invalid pkgbase: {pkgbase!r}")
    if not PKGNAME.fullmatch(str(launcher.get("name", ""))):
        raise ValueError(f"invalid launcher name: {launcher.get('name')!r}")
    if icon_name and not PKGNAME.fullmatch(str(icon_name)):
        raise ValueError(f"invalid icon name: {icon_name!r}")
    name = pkgbase.removesuffix("-bin")
    lines = [
        "[Desktop Entry]",
        f"Name={name}",
        f"Exec=/usr/bin/{launcher['name']} %U",
        "Terminal=false",
        "Type=Application",
    ]
    if icon_name:
        lines.append(f"Icon={icon_name}")
    lines.append("Categories=Network;WebBrowser;")
    return "\n".join(lines) + "\n"


SONAME_TO_PACKAGE = {
    "libgtk-3.so.0": "gtk3",
    "libgtk-4.so.1": "gtk4",
    "libgdk-3.so.0": "gtk3",
    "libgdk_pixbuf-2.0.so.0": "gdk-pixbuf2",
    "libglib-2.0.so.0": "glib2",
    "libgobject-2.0.so.0": "glib2",
    "libgio-2.0.so.0": "glib2",
    "libgmodule-2.0.so.0": "glib2",
    "libpango-1.0.so.0": "pango",
    "libpangocairo-1.0.so.0": "pango",
    "libcairo.so.2": "cairo",
    "libcairo-gobject.so.2": "cairo",
    "libatk-1.0.so.0": "at-spi2-core",
    "libatk-bridge-2.0.so.0": "at-spi2-core",
    "libatspi.so.0": "at-spi2-core",
    "libnss3.so": "nss",
    "libnssutil3.so": "nss",
    "libsmime3.so": "nss",
    "libssl3.so": "nss",
    "libnspr4.so": "nspr",
    "libX11.so.6": "libx11",
    "libX11-xcb.so.1": "libx11",
    "libxcb.so.1": "libxcb",
    "libXcomposite.so.1": "libxcomposite",
    "libXdamage.so.1": "libxdamage",
    "libXext.so.6": "libxext",
    "libXfixes.so.3": "libxfixes",
    "libXrandr.so.2": "libxrandr",
    "libXrender.so.1": "libxrender",
    "libXtst.so.6": "libxtst",
    "libXi.so.6": "libxi",
    "libXcursor.so.1": "libxcursor",
    "libXss.so.1": "libxss",
    "libxkbcommon.so.0": "libxkbcommon",
    "libxkbcommon-x11.so.0": "libxkbcommon-x11",
    "libasound.so.2": "alsa-lib",
    "libpulse.so.0": "libpulse",
    "libcups.so.2": "libcups",
    "libdrm.so.2": "libdrm",
    "libgbm.so.1": "mesa",
    "libEGL.so.1": "libglvnd",
    "libGL.so.1": "libglvnd",
    "libGLESv2.so.2": "libglvnd",
    "libvulkan.so.1": "vulkan-icd-loader",
    "libfontconfig.so.1": "fontconfig",
    "libfreetype.so.6": "freetype2",
    "libharfbuzz.so.0": "harfbuzz",
    "libexpat.so.1": "expat",
    "libdbus-1.so.3": "dbus",
    "libsecret-1.so.0": "libsecret",
    "libsystemd.so.0": "systemd-libs",
    "libudev.so.1": "systemd-libs",
    "libz.so.1": "zlib",
    "liblzma.so.5": "xz",
    "libzstd.so.1": "zstd",
    "libbrotlidec.so.1": "brotli",
    "libpng16.so.16": "libpng",
    "libjpeg.so.8": "libjpeg-turbo",
    "libwebp.so.7": "libwebp",
    "libavcodec.so.62": "ffmpeg",
    "libavformat.so.62": "ffmpeg",
    "libavutil.so.60": "ffmpeg",
    "libopus.so.0": "opus",
    "libvorbis.so.0": "libvorbis",
    "libflac.so.12": "flac",
    "libgcrypt.so.20": "libgcrypt",
    "libgnutls.so.30": "gnutls",
    "libgcc_s.so.1": "gcc-libs",
    "libstdc++.so.6": "gcc-libs",
    "libc.so.6": "glibc",
    "libm.so.6": "glibc",
    "libdl.so.2": "glibc",
    "libpthread.so.0": "glibc",
    "librt.so.1": "glibc",
}


def dependencies_from_elf(needed):
    """Map required sonames to Arch packages; report anything unmapped."""
    dependencies, unmapped = [], []
    for soname in needed or []:
        package = SONAME_TO_PACKAGE.get(soname)
        if not package:
            unmapped.append(soname)
        elif package not in dependencies:
            dependencies.append(package)
    return sorted(dependencies), sorted(set(unmapped))


def _quote(value):
    return "'" + str(value).replace("'", "'" + chr(92) + "''") + "'"


def _pkgdir_path(relative):
    """A $pkgdir-relative path with the archive-derived part single-quoted."""
    return '"$pkgdir"/' + _quote(str(relative).lstrip("/"))


def _validate_recipe_fields(pkgbase, version, repo, source_name, source, checksum, pkgrel):
    """Fail closed on anything that could inject into PKGBUILD/.SRCINFO."""
    if not PKGNAME.fullmatch(str(pkgbase)):
        raise ValueError(f"invalid pkgbase: {pkgbase!r}")
    if not PKGVER.fullmatch(str(version)):
        raise ValueError(f"invalid pkgver: {version!r}")
    if not REPO.fullmatch(str(repo)):
        raise ValueError(f"invalid repository: {repo!r}")
    if not SOURCE_NAME.fullmatch(str(source_name)):
        raise ValueError(f"invalid source filename: {source_name!r}")
    if not str(source) or re.search(r"[\s\x00-\x1f\x7f]", str(source)):
        raise ValueError("invalid source (whitespace/control characters)")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(checksum)):
        raise ValueError("invalid sha256 checksum")
    if not re.fullmatch(r"[1-9][0-9]*", str(pkgrel)):
        raise ValueError(f"invalid pkgrel: {pkgrel!r}")


def render_archive_recipe(pkgbase, version, repo, source_name, source, checksum, layout,
                          elf_evidence=None, pkgrel="1"):
    """Render a -bin recipe for a generic upstream archive."""
    _validate_recipe_fields(pkgbase, version, repo, source_name, source, checksum, pkgrel)
    dependencies, unmapped = dependencies_from_elf((elf_evidence or {}).get("needed") or [])
    launcher = choose_launcher(layout, pkgbase) if not layout.get("fhs_layout") else None
    name = pkgbase.removesuffix("-bin")
    icon = (layout.get("icons") or [None])[0]
    icon_name = name if icon else ""
    description = f"Upstream {name} binary repackaged for Arch Linux"

    head = [
        f"pkgname={_quote(pkgbase)}",
        f"pkgver={_quote(version)}",
        f"pkgrel={pkgrel}",
        f"pkgdesc={_quote(description)}",
        "arch=('x86_64')",
        f"url={_quote(f'https://github.com/{repo}')}",
        "license=('custom')",
    ]
    if dependencies:
        head.append("depends=(" + " ".join(_quote(item) for item in dependencies) + ")")
    head += [
        f"source=({_quote(source)})",
        f"sha256sums=({_quote(checksum)})",
        f"noextract=({_quote(source_name)})",
        "options=('!strip' '!debug')",
    ]
    # Strip only a wrapper root. Hand-built layouts without strip_components
    # fall back to: strip iff single-rooted at a non-FHS root.
    if "strip_components" in layout:
        strip_count = int(layout.get("strip_components") or 0)
    else:
        root_name = str(layout.get("root_prefix") or "").rstrip("/")
        strip_count = 1 if layout.get("single_root") and root_name not in FHS_ROOTS else 0
    strip = f" --strip-components={strip_count}" if strip_count else ""
    body = ["", "package() {"]
    if layout.get("fhs_layout"):
        body.append(f'  bsdtar -xf "$srcdir/{source_name}" -C "$pkgdir"{strip}')
    else:
        install_dir = f'"$pkgdir/opt/{pkgbase}"'
        body.append(f"  install -d {install_dir}")
        body.append(f'  bsdtar -xf "$srcdir/{source_name}" -C {install_dir}{strip}')
        if launcher:
            body.append('  install -d "$pkgdir/usr/bin"')
            body.append(f"  ln -sf {_quote(launcher['target'])} "
                        f"{_pkgdir_path('usr/bin/' + launcher['name'])}")
        if icon:
            body.append('  install -d "$pkgdir/usr/share/icons/hicolor/48x48/apps"')
            body.append(f"  install -Dm644 {_pkgdir_path(f'opt/{pkgbase}/{icon}')} "
                        f"{_pkgdir_path(f'usr/share/icons/hicolor/48x48/apps/{icon_name}.png')}")
        desktop = (layout.get("desktop_entries") or [None])[0]
        if launcher:
            body.append('  install -d "$pkgdir/usr/share/applications"')
            body.append(f"  cat > {_pkgdir_path('usr/share/applications/' + launcher['name'] + '.desktop')}"
                        " <<'DESKTOP'")
            body.extend(render_desktop_entry(pkgbase, launcher, icon_name).rstrip("\n").splitlines())
            body.append("DESKTOP")
        elif desktop:
            body.append('  install -d "$pkgdir/usr/share/applications"')
            body.append(f"  install -Dm644 {_pkgdir_path(f'opt/{pkgbase}/{desktop}')} "
                        f"{_pkgdir_path('usr/share/applications/')}")
    body.append("}")
    pkgbuild = "\n".join(head) + "\n" + "\n".join(body) + "\n"

    srcinfo = [
        f"pkgbase = {pkgbase}",
        f"\tpkgdesc = {description}",
        f"\tpkgver = {version}",
        f"\tpkgrel = {pkgrel}",
        f"\turl = https://github.com/{repo}",
        "\tarch = x86_64",
        "\tlicense = custom",
        *[f"\tdepends = {item}" for item in dependencies],
        f"\tsource = {source}",
        f"\tsha256sums = {checksum}",
        f"\tnoextract = {source_name}",
        "\toptions = !strip",
        "\toptions = !debug",
        "",
        f"pkgname = {pkgbase}",
    ]
    return pkgbuild, "\n".join(srcinfo) + "\n"


_INVALID_PKGVER = "[^0-9A-Za-z._+]"


def release_pkgver(tag):
    """Split a release tag into a legal pkgver and a pkgrel.

    Arch rejects '-', ':' and '/' in pkgver, while release tags routinely carry
    them: "159.0.8154.58-2" is version 159.0.8154.58 at pkgrel 2, and
    "v3.8.55-hotfix.1" has to become 3.8.55_hotfix.1.
    """
    cleaned = (tag or "").strip().lstrip("vV")
    if not cleaned:
        return "0", "1"
    match = re.fullmatch(r"(.+)-(\d+)", cleaned)
    pkgver, pkgrel = (match.group(1), match.group(2)) if match else (cleaned, "1")
    pkgver = re.sub(_INVALID_PKGVER, "_", pkgver).strip("._")
    return (pkgver or "0"), pkgrel
