import ast
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FINGERPRINT = "394F275E3772D67125009847A8CB77F6A2823A5A"


class RepairPathTests(unittest.TestCase):
    def test_build_package_copies_every_module_the_repair_imports(self):
        build = (REPO / "scripts/build-package.sh").read_text(encoding="utf-8")
        match = re.search(r"repair_helpers=\(([^)]*)\)", build)
        self.assertIsNotNone(match)
        copied = set(match.group(1).split())
        # Transitive local imports of the repair entry point.
        needed = {"repair-build-failure.py"}
        queue = ["repair-build-failure.py"]
        while queue:
            tree = ast.parse((REPO / "scripts" / queue.pop()).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for name in names:
                    candidate = f"{name.split('.')[0]}.py"
                    if (REPO / "scripts" / candidate).is_file() and candidate not in needed:
                        needed.add(candidate)
                        queue.append(candidate)
                # Dynamic sibling loads (spec_from_file_location) count too.
                if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                        and node.value.endswith(".py"):
                    candidate = Path(node.value).name
                    if (REPO / "scripts" / candidate).is_file() and candidate not in needed:
                        needed.add(candidate)
                        queue.append(candidate)
        self.assertEqual(copied, needed)

    def test_ephemeral_deviation_fails_closed(self):
        build = (REPO / "scripts/build-package.sh").read_text(encoding="utf-8")
        self.assertIn("repair-applied.json", build)
        self.assertIn("Refusing to publish under the unrepaired recipe hash", build)
        self.assertIn("exit 3", build)


class WorkflowTests(unittest.TestCase):
    def workflows(self):
        return {path.name: path.read_text(encoding="utf-8")
                for path in (REPO / ".github/workflows").glob("*.y*ml")}

    def test_every_action_is_sha_pinned(self):
        for name, text in self.workflows().items():
            for line in text.splitlines():
                match = re.search(r"uses:\s*(\S+)", line)
                if not match or match.group(1).startswith("./"):
                    continue
                self.assertRegex(match.group(1), r"@[0-9a-f]{40}$",
                                 f"{name}: unpinned action {match.group(1)}")

    def test_no_secrets_inherit_and_daily_passes_only_router_auth(self):
        for name, text in self.workflows().items():
            self.assertIsNone(re.search(r"secrets\s*:\s*inherit", text), name)
        daily = self.workflows()["daily-maintenance.yml"]
        referenced = set(re.findall(r"secrets\.([A-Z0-9_]+)", daily))
        self.assertEqual(referenced, {"AI_ROUTER_AUTH"})
        self.assertNotIn("REPO_GPG", daily)
        self.assertNotIn("CLOUDFLARE", daily)


class InstallTrustTests(unittest.TestCase):
    def test_readme_verifies_fingerprint_and_requires_database_signature(self):
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        self.assertIn(FINGERPRINT, readme)
        self.assertIn(f"--lsign-key {FINGERPRINT}", readme)
        self.assertIn("SigLevel = Required DatabaseRequired", readme)
        self.assertNotIn("DatabaseOptional", readme)
        self.assertIn("above", readme.lower())
        self.assertIn("shadow", readme.lower())

    def test_committed_public_key_matches_documented_fingerprint(self):
        key = (REPO / "keys/repo-key.asc").read_text(encoding="utf-8")
        self.assertIn("BEGIN PGP PUBLIC KEY BLOCK", key)
        self.assertNotIn("PRIVATE", key)
        keys_readme = (REPO / "keys/README.md").read_text(encoding="utf-8")
        spaced = " ".join(FINGERPRINT[i:i + 4] for i in range(0, len(FINGERPRINT), 4))
        normalised = re.sub(r"\s+", " ", keys_readme)
        self.assertIn(spaced, normalised)
        self.assertEqual(key.count("BEGIN PGP PUBLIC KEY BLOCK"), 1)

    def test_cloudflare_tokens_are_secrets_not_vars(self):
        for path in sorted(REPO.glob("workers/*/wrangler.toml")):
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            for key in data.get("vars", {}):
                self.assertIsNone(
                    re.search(r"(?i)(^|_)token(_|$)|secret|password|api[_-]?key", key),
                    f"{path}: {key} must be a Worker secret, not a var")
        router_readme = (REPO / "workers/ai-router/README.md").read_text(encoding="utf-8")
        self.assertIn("wrangler secret put CF_API_TOKEN", router_readme)
        self.assertNotIn("variables by choice", router_readme)


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class CatalogSchemaTests(unittest.TestCase):
    def setUp(self):
        self.catalog = _load("f10_catalog", "scripts/catalog.py")

    def descriptor(self, **overrides):
        data = {"pkgbase": "foo", "source": "aur", "aur_pkgbase": "foo",
                "acquisition": "aur-recipe", "build_method": "source_build",
                "source_origin": "aur"}
        data.update(overrides)
        return data

    def test_unknown_key_and_wrong_type_rejected(self):
        with self.assertRaisesRegex(ValueError, "unknown package.toml"):
            self.catalog._validate_descriptor(
                "foo", self.descriptor(build_methd="source_build"))
        with self.assertRaisesRegex(ValueError, "must be a non-empty string"):
            self.catalog._validate_descriptor(
                "foo", self.descriptor(source=["aur"]))
        with self.assertRaisesRegex(ValueError, "must be a boolean"):
            self.catalog._validate_descriptor(
                "foo", self.descriptor(include_prereleases="false"))

    def test_cross_field_incoherence_rejected(self):
        with self.assertRaisesRegex(ValueError, "incoherent"):
            self.catalog._validate_descriptor(
                "foo", self.descriptor(acquisition="github-source"))
        with self.assertRaisesRegex(ValueError, "all-or-none"):
            self.catalog._validate_descriptor("foo-bin", {
                "pkgbase": "foo-bin", "source": "custom",
                "acquisition": "upstream-binary",
                "build_method": "upstream_binary",
                "source_origin": "github_release",
                "github_repo": "o/foo", "release_asset": "foo.deb"})

    def test_cli_typo_fails(self):
        self.assertEqual(self.catalog.main(["matrx"]), 2)
        self.assertEqual(self.catalog.main(["matrix", "extra"]), 2)

    def test_pkgbuild_srcinfo_identity_cross_checked(self):
        from catalog_allowlist import parse_srcinfo
        parsed = parse_srcinfo(
            "pkgbase = foo\n\tpkgver = 1\n\tpkgrel = 1\n\tarch = x86_64\n"
            "\tsource = https://e.invalid/foo-1.tgz\n\tsha256sums = aaa\n"
            "\npkgname = foo\n")
        good = ("pkgname=foo\npkgver=1\npkgrel=1\narch=('x86_64')\n"
                "source=(\"https://e.invalid/foo-$pkgver.tgz\")\n"
                "sha256sums=('aaa')\n")
        self.catalog._cross_check_identity("foo", good, parsed)
        with self.assertRaisesRegex(ValueError, "pkgver"):
            self.catalog._cross_check_identity(
                "foo", good.replace("pkgver=1", "pkgver=2"), parsed)


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(REPO / "scripts"))
        import package_metadata
        self.pm = package_metadata

    def test_declared_provenance_must_match_recipe(self):
        recipe = "pkgname=foo-bin\nbuild() { make; }\n"
        with self.assertRaisesRegex(ValueError, "contradicts"):
            self.pm.resolve_provenance(
                {"acquisition": "custom", "build_method": "upstream_binary",
                 "source_origin": "github_release"}, recipe)
        with self.assertRaisesRegex(ValueError, "contradicts acquisition"):
            self.pm.resolve_provenance(
                {"acquisition": "aur-binary", "source_origin": "github_release"},
                "pkgname=foo-bin\npackage() { true; }\n")
        with self.assertRaisesRegex(ValueError, "unsupported acquisition"):
            self.pm.resolve_provenance({"acquisition": "aur-recip"}, recipe)

    def test_detection_spoofs_and_makedepends(self):
        detect = self.pm.detect_build_method
        self.assertEqual(detect("pkgname=foo # -bin\nprepare() { true; }"),
                         "source_build")
        self.assertEqual(detect("pkgname=foo-bin-extra\nprepare() { true; }"),
                         "source_build")
        self.assertEqual(detect("pkgname='tool-bin'\n  function build { make; }"),
                         "source_build")
        self.assertEqual(detect("pkgname=tool-bin\nmakedepends=('rust')\n"
                                "package() { cargo build; }"), "source_build")
        self.assertEqual(detect("pkgname=tool-bin\n"
                                "makedepends=('binutils' 'libarchive')\n"
                                "prepare() { bsdtar -xf x; }"), "upstream_binary")


class BuildMatrixTests(unittest.TestCase):
    def setUp(self):
        self.matrix = _load("f10_build_matrix", "scripts/build-matrix.py")

    def test_strict_args(self):
        self.assertEqual(self.matrix._parse_args(
            ["https://e.invalid/", "TRUE"]), ("https://e.invalid", True))
        for argv in (["https://e.invalid", "ture"], ["http://e.invalid"],
                     ["https://e.invalid?x=1"], ["https://e.invalid", "true", "x"]):
            with self.assertRaises(ValueError, msg=str(argv)):
                self.matrix._parse_args(argv)

    def test_malformed_status_is_value_error_not_crash(self):
        with self.assertRaisesRegex(ValueError, "malformed published status"):
            self.matrix.deletion_sentinel(
                ["not-a-dict"], [{"pkgbase": "foo"}], {"pkgnames": {}})

    def test_sentinel_collision_is_blocked(self):
        sentinel, stale = self.matrix.deletion_sentinel(
            [{"name": "gone", "pkgbase": "gone", "version": "1-1"}],
            [{"pkgbase": "__catalog_deletion__"}], {"pkgnames": {}})
        self.assertIsNone(sentinel)
        self.assertEqual(stale[0]["name"], "gone")


class AiReviewGateTests(unittest.TestCase):
    def setUp(self):
        self.review = _load("f10_review", "scripts/request-ai-package-review.py")
        self.pkgbuild = ("pkgname=x\npkgver=1\n_sum=aaa\n"
                         "source=(\"https://e.invalid/$pkgver.tgz\")\n"
                         "sha256sums=($_sum)\n")
        self.srcinfo = ("pkgbase = x\n\tpkgver = 1\n"
                        "\tsource = https://e.invalid/1.tgz\n"
                        "\tsha256sums = aaa\n\npkgname = x\n")
        self.files = [{"path": "packages/x/PKGBUILD", "content": self.pkgbuild},
                      {"path": "packages/x/.SRCINFO", "content": self.srcinfo}]

    def change(self, content, path="packages/x/PKGBUILD"):
        return [{"path": path, "content": content}]

    def test_effective_source_and_checksum_preservation(self):
        facts = self.review.source_facts
        self.assertTrue(facts(self.files, []))
        self.assertFalse(facts(self.files, self.change(
            self.pkgbuild.replace("pkgver=1", "pkgver=2"))))
        self.assertFalse(facts(self.files, self.change(
            self.pkgbuild.replace("_sum=aaa", "_sum=evil"))))
        self.assertFalse(facts(self.files, self.change(
            self.pkgbuild + "sha256sums+=('evil')\n")))
        self.assertFalse(facts(self.files, self.change(
            self.pkgbuild + "sha256sums_x86_64=('evil')\n")))
        self.assertFalse(facts(self.files, self.change(
            "evil", "packages/x/x.install")))

    def test_oversized_recipe_truncates_instead_of_evading(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "packages" / "x-bin"
            folder.mkdir(parents=True)
            (folder / "PKGBUILD").write_text(
                "pkgname=x-bin\n" + "# pad\n" * 5000, encoding="utf-8")
            original = self.review.ROOT
            self.review.ROOT = Path(tmp)
            try:
                files, manifest = self.review.package_files("x-bin")
            finally:
                self.review.ROOT = original
        self.assertTrue(files)
        self.assertLessEqual(len(files[0]["content"]),
                             self.review.MAX_FILE_CHARS)
        self.assertTrue(manifest[0]["truncated"])


class InspectorPartialEvidenceTests(unittest.TestCase):
    def test_rpm_partial_and_truncation_flags(self):
        rpm = _load("f10_rpm", "scripts/inspect-rpm.py")
        result = rpm.summarize_rpm_payload(
            ["./usr/bin/foo", "../evil"]
            + [f"./usr/share/f{i}" for i in range(30)],
            metadata={"requires": [f"pkg{i}" for i in range(60)]},
            truncated=True, partial=True)
        self.assertTrue(result["partial"])
        self.assertTrue(result["listing_truncated"])
        self.assertEqual(result["unsafe_member_count"], 1)
        self.assertEqual(result["requires_count"], 60)
        self.assertTrue(result["requires_truncated"])
        with self.assertRaisesRegex(ValueError, "url is invalid"):
            rpm.parse_rpm_queryformat(
                "foo\n1-1\nx86_64\nMIT\nINJECTED\nreal-url\n")

    def test_appimage_partial_and_truncation_flags(self):
        app = _load("f10_appimage", "scripts/inspect-appimage.py")
        result = app.summarize_appdir(
            ["squashfs-root/AppRun", "squashfs-root/../evil",
             "squashfs-root/usr/lib/libx.so"]
            + [f"squashfs-root/usr/lib/lib{i}.so" for i in range(50)],
            truncated=True, partial=True)
        self.assertTrue(result["partial"])
        self.assertEqual(result["unsafe_member_count"], 1)
        self.assertTrue(result["bundled_libraries_truncated"])
        self.assertFalse(app.summarize_appdir(
            ["squashfs-root/myresources/app.asar"])["looks_like_electron"])


class HeartbeatAndDependabotTests(unittest.TestCase):
    def test_dependabot_grouped_and_limited(self):
        text = (REPO / ".github/dependabot.yml").read_text(encoding="utf-8")
        self.assertIn("open-pull-requests-limit:", text)
        self.assertIn("groups:", text)
        self.assertIn("github-actions:", text)

    def test_heartbeat_health_and_retry_after(self):
        script = """
import worker, {__test} from "./workers/maintenance-heartbeat/worker.js";
let r = await worker.fetch(new Request("https://x/health"), {});
if (r.status !== 503) throw new Error("missing env must be unhealthy");
let delays = [], calls = 0;
const fake = async () => ++calls < 2
  ? new Response(JSON.stringify({message: "slow down"}),
      {status: 429, headers: {"retry-after": "60"}})
  : new Response(null, {status: 204});
await __test.dispatchMaintenance(
  {GITHUB_DISPATCH_TOKEN: "t", GITHUB_OWNER: "o", GITHUB_REPO: "r"},
  Date.now(), fake, async (ms) => delays.push(ms));
if (delays[0] !== 60000) throw new Error("Retry-After not honoured: " + delays);
"""
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=REPO, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)



class ReviewBlockerPipelineTests(unittest.TestCase):
    """B2/B4/B6/B7 wiring and routine -bin provenance shapes."""

    def setUp(self):
        sys.path.insert(0, str(REPO / "scripts"))
        import package_metadata
        self.pm = package_metadata

    def test_routine_bin_shapes_are_upstream_binary(self):
        detect = self.pm.detect_build_method
        for recipe in (
                "pkgname=foo-bin\ncheck() { ./foo --version; }",
                "pkgname=foo-bin\nbuild() { bsdtar -xf foo.tgz; }",
                "pkgname=foo-bin\npackage() { make DESTDIR=\"$pkgdir\" install; }",
                "pkgname=foo-bin\nmakedepends=('nodejs')\n"
                "package() { asar pack app app.asar; }"):
            self.assertEqual(detect(recipe), "upstream_binary", recipe)
        for recipe in (
                "pkgname=foo\nbuild() { make; }",
                "pkgname=foo-bin\nbuild() { ./build.sh; }",
                "pkgname=foo\ncheck() { ctest; }",
                "pkgname=foo\npackage() { make install; }"):
            self.assertEqual(detect(recipe), "source_build", recipe)

    def test_pattern_replacement_and_carch_case_parse(self):
        _, env = self.pm.parse_assignments(
            "_ver=1.2-3\npkgver=${_ver//-/.}\n"
            "case $CARCH in\n"
            "  x86_64) source=(\"https://e.invalid/foo-x64.tgz\") ;;\n"
            "  aarch64) source=(\"https://e.invalid/foo-arm.tgz\") ;;\n"
            "esac\n")
        self.assertEqual(env["pkgver"], "1.2.3")
        self.assertEqual(env["source_x86_64"],
                         ["https://e.invalid/foo-x64.tgz"])
        self.assertEqual(env["source_aarch64"],
                         ["https://e.invalid/foo-arm.tgz"])

    def test_workflow_wires_escape_hatches_and_repo_name(self):
        text = (REPO / ".github/workflows/build-publish.yml").read_text(
            encoding="utf-8")
        for needle in ("allow_first_publish", "allow_mass_deletion",
                       "ARCH_REPO_ALLOW_FIRST_PUBLISH",
                       "ARCH_REPO_ALLOW_MASS_DELETION",
                       "ARCH_REPO_ALLOW_MASS_PRUNE"):
            self.assertIn(needle, text)
        verify = text[text.index("verify-and-close"):]
        self.assertIn("REPO_NAME: ${{ vars.REPO_NAME", verify)

    def test_empty_catalog_needs_mass_deletion_token(self):
        sys.path.insert(0, str(REPO / "scripts"))
        import catalog as catalog_module
        with tempfile.TemporaryDirectory() as tmp:
            packages = Path(tmp) / "packages"
            packages.mkdir()
            with self.assertRaisesRegex(ValueError, "catalog is empty"):
                catalog_module.catalog(packages)
            (packages / ".allow-mass-deletion").write_text(
                "last-bin\n", encoding="utf-8")
            self.assertEqual(catalog_module.catalog(packages), [])


if __name__ == "__main__":
    unittest.main()
