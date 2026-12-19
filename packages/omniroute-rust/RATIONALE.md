# omniroute-rust

Test package requested by the owner. No upstream release/tag exists yet, so
this recipe builds from source pinned to catchup/main commit
498cc31f3c0a7442cf514de13ee8ca4a406a9f90. pkgrel=10 is the import-fix exception bundle
approved by Pedro: restore picker keeps the picked file and sqlite options
visible plus restore-flow audit hardening (#188), and the catalog detail /
automatic base-URL discovery work merged since the pkgrel=9 pin (#186,
#187). When a vX.Y.Z release is tagged, switch to the upstream
omniroute-rust-bin release asset instead.
