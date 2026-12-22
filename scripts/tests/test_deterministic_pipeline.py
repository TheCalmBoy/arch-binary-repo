import ast
import re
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
                    candidate = f"{name}.py"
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
                for path in (REPO / ".github/workflows").glob("*.yml")}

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
            self.assertNotIn("secrets: inherit", text, name)
        daily = self.workflows()["daily-maintenance.yml"]
        self.assertEqual(daily.count("AI_ROUTER_AUTH: ${{ secrets.AI_ROUTER_AUTH }}"), 2)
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
        self.assertIn(spaced[:24], keys_readme.replace("  ", " "))

    def test_cloudflare_tokens_are_secrets_not_vars(self):
        for path in ("workers/ai-router/wrangler.toml",
                     "workers/maintenance-heartbeat/wrangler.toml"):
            text = (REPO / path).read_text(encoding="utf-8")
            vars_section = text.split("[vars]", 1)[1]
            self.assertNotIn("TOKEN", vars_section.split("[", 1)[0], path)
            self.assertIn("secret", text.lower(), path)
        router_readme = (REPO / "workers/ai-router/README.md").read_text(encoding="utf-8")
        self.assertIn("wrangler secret put CF_API_TOKEN", router_readme)
        self.assertNotIn("variables by choice", router_readme)


if __name__ == "__main__":
    unittest.main()
