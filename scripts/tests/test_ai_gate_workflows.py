import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def read(relative):
    return (REPO / relative).read_text(encoding="utf-8")


class IntakeLabelGateTests(unittest.TestCase):
    def test_only_the_add_package_label_starts_intake(self):
        workflow = read(".github/workflows/package-intake.yml")
        self.assertIn("types: [opened, reopened, labeled]", workflow)
        self.assertIn("contains(github.event.issue.labels.*.name, 'add-package')", workflow)
        self.assertIn("github.event.label.name == 'add-package'", workflow)
        # The old tautology that fired on every issue is gone.
        self.assertNotIn("github.event.issue.title != ''", workflow)

    def test_template_applies_the_label(self):
        self.assertIn("labels: [add-package]", read(".github/ISSUE_TEMPLATE/add-package.yml"))

    def test_llm_is_fallback_only_via_deterministic_payload_command(self):
        workflow = read(".github/workflows/package-intake.yml")
        self.assertIn("scripts/package-intake.py router-payload", workflow)
        self.assertIn("LLM was not invoked", workflow)


class AutoMergeBindingTests(unittest.TestCase):
    def setUp(self):
        workflow = read(".github/workflows/build-publish.yml")
        self.section = workflow[workflow.index("  auto-merge:"):]

    def test_merge_is_bound_to_the_built_sha(self):
        self.assertIn("BUILT_SHA: ${{ github.sha }}", self.section)
        self.assertIn('--match-head-commit "$BUILT_SHA"', self.section)
        self.assertIn("headRefOid", self.section)

    def test_author_must_be_the_intake_bot(self):
        self.assertIn("github-actions[bot]", self.section)
        self.assertIn("is not the intake bot; not auto-merging", self.section)

    def test_no_human_review_step_is_introduced(self):
        self.assertNotIn("leaving it for review", self.section)
        self.assertIn("no human review", self.section)


if __name__ == "__main__":
    unittest.main()
