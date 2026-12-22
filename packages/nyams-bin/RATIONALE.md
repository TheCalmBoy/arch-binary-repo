# nyams-bin

Owner's own media-stack manager. Upstream builds the Arch package itself
(`packaging/arch/PKGBUILD` + `.github/workflows/arch-package.yml` in
TheCalmBoy/nyams, archlinux:base-devel container, wheel via
python-build/python-installer, 111 tests in check()) and attaches
`nyams-<ver>-1-any.pkg.tar.zst` + `SHA256SUMS` to each `v*` release, so
this recipe repacks the upstream package exactly like pacz-bin.
`-bin` per repo naming: contents compiled/packaged upstream, even though
the payload is architecture-independent Python.

Blocker before merge: nyams is currently a private repository, so this
repo's builder cannot download the release asset yet. Merge once either
nyams is public, or a read token for it is wired into the build. Note
publishing the package also publishes the Python source inside it.
sha256sums is SKIP until the first release build lands; pin it from the
release SHA256SUMS at merge time.
