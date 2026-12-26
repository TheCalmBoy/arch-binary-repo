import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
from package_metadata import (  # noqa: E402
    detect_build_method,
    detect_source_origin,
    enforce_naming,
    provenance_toml_lines,
    resolve_provenance,
)

EXTRACT_ONLY = """pkgname=tool-bin
pkgver=1.0
pkgrel=1
arch=('x86_64')
makedepends=('binutils' 'libarchive')
source=('tool-bin.deb::https://example.invalid/tool.deb')
sha256sums=('0' * 64)

package() {
  ar p "$srcdir/tool-bin.deb" data.tar.zst | bsdtar -xpf - -C "$pkgdir"
}
"""

COMPILED = """pkgname=tool-bin
pkgver=1.0
pkgrel=1
arch=('x86_64')
makedepends=('cargo')
source=('tool-1.0.tar.gz::https://example.invalid/tool-1.0.tar.gz')

build() {
  cd "$srcdir/tool-$pkgver"
  cargo build --release
}
"""

VCS = """pkgname=tool-git
pkgver=r1.abcdef
arch=('x86_64')
source=('git+https://example.invalid/tool.git')

pkgver() {
  cd tool
  printf 'r%s.%s' "$(git rev-list --count HEAD)" "$(git rev-parse --short HEAD)"
}
"""

COMMENTED = """pkgname=tool-bin
pkgver=1.0
arch=('x86_64')
# build() {
#   make
# }
package() {
  install -Dm755 tool "$pkgdir/usr/bin/tool"
}
"""


class BuildMethodTests(unittest.TestCase):
    def test_extract_only_recipe_is_an_upstream_binary(self):
        self.assertEqual(detect_build_method(EXTRACT_ONLY), "upstream_binary")

    def test_makedepends_alone_does_not_imply_a_source_build(self):
        self.assertIn("makedepends", EXTRACT_ONLY)
        self.assertEqual(detect_build_method(EXTRACT_ONLY), "upstream_binary")

    def test_build_function_marks_a_source_build(self):
        self.assertEqual(detect_build_method(COMPILED), "source_build")

    def test_vcs_pkgver_function_marks_a_source_build(self):
        self.assertEqual(detect_build_method(VCS), "source_build")

    def test_commented_out_build_function_is_ignored(self):
        self.assertEqual(detect_build_method(COMMENTED), "upstream_binary")

    def test_prepare_and_check_also_count(self):
        # prepare() outside a -bin repack is part of a source build, and a
        # check() running a real test suite marks a source build; a trivial
        # check() that merely runs the upstream binary stays upstream_binary
        # (routine -bin shape, see detect_build_method).
        self.assertEqual(
            detect_build_method("pkgname=x\nprepare() {\n  true\n}\n"), "source_build"
        )
        self.assertEqual(
            detect_build_method("pkgname=x\ncheck() {\n  pytest\n}\n"), "source_build"
        )
        self.assertEqual(
            detect_build_method("pkgname=x\ncheck() {\n  true\n}\n"), "upstream_binary"
        )


class ProvenanceTests(unittest.TestCase):
    def test_explicit_provenance_is_preserved(self):
        data = {"acquisition": "upstream-binary", "build_method": "upstream_binary", "source_origin": "github_release"}
        self.assertEqual(resolve_provenance(data, EXTRACT_ONLY), ("upstream_binary", "github_release"))

    def test_missing_provenance_is_derived_from_recipe_and_acquisition(self):
        self.assertEqual(resolve_provenance({"acquisition": "aur-recipe"}, COMPILED), ("source_build", "aur"))
        self.assertEqual(resolve_provenance({"acquisition": "custom"}, EXTRACT_ONLY), ("upstream_binary", "unknown"))

    def test_contradicting_provenance_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "contradicts acquisition"):
            resolve_provenance({"acquisition": "aur-source", "build_method": "upstream_binary"}, EXTRACT_ONLY)

    def test_unknown_values_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "unsupported build_method"):
            resolve_provenance({"acquisition": "custom", "build_method": "compiled"}, EXTRACT_ONLY)
        with self.assertRaisesRegex(ValueError, "unsupported source_origin"):
            resolve_provenance({"acquisition": "custom", "source_origin": "ftp"}, EXTRACT_ONLY)

    def test_toml_lines_are_valid_provenance(self):
        self.assertEqual(
            provenance_toml_lines("source_build", "git"),
            ['build_method = "source_build"', 'source_origin = "git"'],
        )
        with self.assertRaises(ValueError):
            provenance_toml_lines("nope", "git")

    def test_source_origin_defaults_per_acquisition(self):
        self.assertEqual(detect_source_origin("aur-recipe"), "aur")
        self.assertEqual(detect_source_origin("github-source"), "github_release")
        self.assertEqual(detect_source_origin("unheard-of"), "unknown")


class NamingRuleTests(unittest.TestCase):
    def test_upstream_binary_packages_must_end_in_bin(self):
        enforce_naming("upstream_binary", "tool-bin")
        for name in ("tool", "tool-debug"):
            with self.subTest(pkgbase=name):
                with self.assertRaisesRegex(ValueError, "must end in -bin"):
                    enforce_naming("upstream_binary", name)

    def test_source_builds_keep_their_real_name(self):
        enforce_naming("source_build", "python-uuid7")
        enforce_naming("source_build", "graftcp")
        enforce_naming("source_build", "tool-bin")

    def test_unknown_modes_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "unsupported build_method"):
            enforce_naming("compiled", "tool")


class CatalogueProvenanceTests(unittest.TestCase):
    """The catalogued packages must declare consistent provenance."""

    def test_every_package_resolves_to_a_supported_build_method(self):
        import tomllib

        packages = SCRIPTS.parent / "packages"
        for folder in sorted(path for path in packages.iterdir() if path.is_dir()):
            with self.subTest(pkgbase=folder.name):
                data = tomllib.loads((folder / "package.toml").read_text(encoding="utf-8"))
                recipe = (folder / "PKGBUILD").read_text(encoding="utf-8")
                build_method, source_origin = resolve_provenance(data, recipe)
                self.assertIn(build_method, {"upstream_binary", "source_build"})
                self.assertIn(source_origin, {"github_release", "aur", "git", "local", "unknown"})


if __name__ == "__main__":
    unittest.main()
