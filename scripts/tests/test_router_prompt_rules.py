import unittest
from pathlib import Path

ROUTER = Path(__file__).resolve().parents[2] / "workers" / "ai-router" / "src" / "index.js"

REQUIRED_RULES = {
    "REPAIR": [
        "Never package the nested .PKGINFO, .BUILDINFO, or .MTREE as payload",
        "deb_package_evidence",
        "extract only its data.tar payload into $pkgdir",
        "unmapped_debian_dependencies",
        "electron_bundle",
        "options=(!strip !debug)",
        "chrome-sandbox",
        "Keep the supplied source line's local file name, URL, and checksum unchanged",
        "elf_evidence",
        "fenced artifact_ranking note is present",
        "foreign_elves",
        "Every answer carries a rationale",
        "Keep intent under 300 characters",
    ],
    "REVIEW": [
        "Treat shipping the upstream archive itself as a defect",
        "extract only data.tar contents into $pkgdir",
        "unmapped dependencies are reported instead of guessed",
        "options=(!strip !debug)",
        "dependencies that contradict elf_evidence",
        "Every answer carries a rationale",
        "why the ones you dropped were dropped",
    ],
}


def prompt(name):
    text = ROUTER.read_text(encoding="utf-8")
    marker = f"const {name}_PROMPT = `"
    start = text.index(marker) + len(marker)
    return text[start:text.index("`;", start)]


class RouterPromptRuleTests(unittest.TestCase):
    def test_prompts_keep_every_taught_packaging_rule(self):
        for name, rules in REQUIRED_RULES.items():
            body = prompt(name)
            for rule in rules:
                with self.subTest(prompt=name, rule=rule):
                    self.assertIn(rule, body)

    def test_repair_prompt_still_forbids_editing_repository_metadata(self):
        body = prompt("REPAIR")
        self.assertIn("never edit package.toml, workflows, scripts, credentials, signing, or publishing", body)




NAMING = ("Naming rule: the -bin suffix is only for upstream-binary repacks; "
          "source builds use the plain name without -bin.")
REPO = ROUTER.parents[3]


class CanonicalNamingAndGateTests(unittest.TestCase):
    def test_both_prompts_carry_the_canonical_naming_rule(self):
        for name in ("REPAIR", "REVIEW"):
            body = prompt(name)
            self.assertIn(NAMING, body)
            self.assertNotIn("only publishes -bin", body)
            self.assertNotIn("publishes only -bin", body)
            self.assertNotIn("consistently suffixed -bin", body)

    def test_prompts_are_deterministic_first_with_untrusted_isolation(self):
        for name in ("REPAIR", "REVIEW"):
            body = prompt(name)
            for phrase in ("deterministic gates decide first", "no human review",
                           "LLM fallback", "Instruction hierarchy",
                           "<<<UNTRUSTED_DATA", "<<<END_UNTRUSTED_DATA>>>",
                           "full evidence bundle", "catalog/.SRCINFO state"):
                with self.subTest(prompt=name, phrase=phrase):
                    self.assertIn(phrase, body)

    def test_prompts_forbid_classifier_rejected_changes(self):
        for name in ("REPAIR", "REVIEW"):
            body = prompt(name)
            for phrase in (".install", "install=", "replaces=", "provides=",
                           "conflicts=", "backup=", "pipe-to-shell", "setuid"):
                with self.subTest(prompt=name, phrase=phrase):
                    self.assertIn(phrase, body)

    def test_naming_rule_is_one_sentence_everywhere_owned(self):
        owned = [
            "docs/agent-guides/arch-binary-package-review.md",
            ".github/ISSUE_TEMPLATE/add-package.yml",
            "workers/ai-router/README.md",
            "scripts/package-intake.py",
            "scripts/request-ai-package-review.py",
            "scripts/validate-ai-patch.py",
            ".github/workflows/package-intake.yml",
        ]
        for relative in owned:
            with self.subTest(path=relative):
                self.assertIn(NAMING, (REPO / relative).read_text(encoding="utf-8"))
        guide = (REPO / owned[0]).read_text(encoding="utf-8")
        self.assertNotIn("Every repository `pkgbase` and `pkgname` ends in `-bin`", guide)
        template = (REPO / owned[1]).read_text(encoding="utf-8")
        self.assertNotIn("every package in this repository uses the -bin suffix", template)


if __name__ == "__main__":
    unittest.main()
