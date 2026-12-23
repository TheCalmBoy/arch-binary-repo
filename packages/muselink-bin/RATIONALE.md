# muselink-bin rationale

Upstream Aenvo/MuseLink ships a Tauri desktop app as .deb, AppImage, and
other platform installers. The .deb is repacked (not the AppImage) so the
system webkit2gtk-4.1/gtk3 are used instead of 240+ MiB of bundled libraries.

- Version 0.7.3, asset `MuseLink-0.7.3-linux-x64.deb`, SHA-256 pinned from
  the release `SHA256SUMS.txt` and verified against the downloaded file.
- Depends from the .deb control file (libayatana-appindicator3-1,
  libwebkit2gtk-4.1-0, libgtk-3-0) mapped to Arch names, plus librsvg,
  gstreamer/gst-plugins-base for the bundled `libgsttauriasset.so`, and
  hicolor-icon-theme for the shipped icons.
- bubblewrap/tailscale/git are optdepends: sandboxing, the remote approval
  console tunnel, and coding-agent dispatch use them when present.
- Verified by hand in a VM before packaging: folder scope enforcement,
  approval tiers, agent token cannot self-approve, audit log. Desktop GUI
  rendering is verified on the user's PC after install.
