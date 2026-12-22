# nyams-bin

Owner's own media-stack manager. Upstream builds the Arch package itself
(`packaging/arch/PKGBUILD` + `.github/workflows/arch-package.yml` in
TheCalmBoy/nyams, archlinux container, cargo check/clippy/test + clean-install
smoke) and attaches `nyams-<ver>-1-x86_64.pkg.tar.zst` + `SHA256SUMS` to each
`v*` release, so this recipe repacks the upstream package exactly like
pacz-bin. Since 0.2.0 nyams is a Rust single binary (x86_64, glibc/gcc-libs;
podman/podman-compose for the stack), replacing the Python package.
sha256sums is pinned from the release SHA256SUMS.
