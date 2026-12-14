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
        "artifact_ranking carries a note",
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


if __name__ == "__main__":
    unittest.main()
