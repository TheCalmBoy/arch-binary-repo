import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def read(relative):
    return (REPO / relative).read_text(encoding="utf-8")


class IntakeLabelGateTests(unittest.TestCase):
    def test_label_or_form_shape_starts_intake(self):
        workflow = read(".github/workflows/package-intake.yml")
        self.assertIn("types: [opened, reopened, labeled]", workflow)
        self.assertIn("github.event.label.name == 'add-package'", workflow)
        # Form-shaped issues start even if the label is missing: a missing
        # add-package label once skipped every job with no comment at all.
        self.assertIn("startsWith(github.event.issue.title, 'Add package:')", workflow)
        self.assertIn("'### Package name'", workflow)
        self.assertNotIn("github.event.issue.title != ''", workflow)

    def test_permission_is_checked_before_checkout_or_resolution(self):
        workflow = read(".github/workflows/package-intake.yml")
        authorize = workflow[workflow.index("  authorize:"):workflow.index("  reject-untrusted:")]
        self.assertLess(authorize.index("id: permission"), authorize.index("actions/checkout"))
        self.assertIn("steps.permission.outputs.allowed == 'true'", authorize)

    def test_every_authorize_failure_comments_on_the_issue(self):
        workflow = read(".github/workflows/package-intake.yml")
        self.assertIn("notify-authorize-failure:", workflow)
        self.assertIn("already-in-repo:", workflow)
        self.assertIn("group: package-intake-${{ github.event.issue.number || inputs.issue_number }}", workflow)

    def test_template_applies_the_label_and_only_requires_a_name(self):
        template = read(".github/ISSUE_TEMPLATE/add-package.yml")
        self.assertIn("labels: [add-package]", template)
        self.assertIn("- Figure it out", template)
        # Exactly one required field: the package name.
        self.assertEqual(template.count("required: true"), 1)

    def test_manual_dispatch_can_restart_an_existing_request(self):
        workflow = read(".github/workflows/package-intake.yml")
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("asset_override:", workflow)
        self.assertIn("needs.authorize.outputs.issue_number", workflow)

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
        self.assertIn("scripts/auto-merge-gate.py", self.section)

    def test_aur_and_repair_branches_reach_auto_merge(self):
        self.assertIn("github.ref_name == 'automation/aur-recipe-updates'", self.section)
        self.assertIn("automation/upstream-recipe-repair-", self.section)

    def test_branch_build_failure_and_publish_verification_comment(self):
        self.assertIn("notify-branch-build:", self.section)
        self.assertIn("verify-and-close:", self.section)
        self.assertIn("scripts/verify-published.py", self.section)

    def test_no_human_review_step_is_introduced(self):
        self.assertNotIn("leaving it for review", self.section)
        self.assertIn("no human review", self.section)


class AurDispatchTests(unittest.TestCase):
    def test_dispatch_is_a_separate_job_gated_on_pr_operation(self):
        workflow = read(".github/workflows/update-aur.yml")
        self.assertIn("dispatch-build:", workflow)
        self.assertIn("pr_operation == 'created'", workflow)
        daily = read(".github/workflows/daily-maintenance.yml")
        self.assertIn("reconcile-package-issues:", daily)


if __name__ == "__main__":
    unittest.main()
