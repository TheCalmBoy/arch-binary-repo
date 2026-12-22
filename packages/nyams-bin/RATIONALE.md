# nyams-bin

Owner's own media-stack manager. Upstream builds the Arch package itself
(`packaging/arch/PKGBUILD` + `.github/workflows/arch-package.yml` in
TheCalmBoy/nyams, archlinux:base-devel container, wheel via
python-build/python-installer, 111 tests in check()) and attaches
`nyams-<ver>-1-any.pkg.tar.zst` + `SHA256SUMS` to each `v*` release, so
this recipe repacks the upstream package exactly like pacz-bin.
`-bin` per repo naming: contents compiled/packaged upstream, even though
the payload is architecture-independent Python.


nyams is public and the v0.1.0 release asset is downloadable;
sha256sums is pinned from the release SHA256SUMS.
