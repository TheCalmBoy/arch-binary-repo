import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def read(relative):
    return (REPO / relative).read_text(encoding="utf-8")


# Minimal structural parsing (CI has no YAML library): jobs, steps and
# their mapping keys by indentation, so assertions bind to the actual
# checkout/step configuration rather than to comments mentioning it.

def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _child_block(lines, indent, key):
    prefix = " " * indent + key + ":"
    for index, line in enumerate(lines):
        if line.startswith(prefix) and (
                len(line) == len(prefix) or line[len(prefix)] in " \t"):
            block = []
            for following in lines[index + 1:]:
                if following.strip() and _indent(following) <= indent:
                    break
                block.append(following)
            return line[len(prefix):].strip(), block
    return None, []


def _scalar_map(lines, indent):
    result = {}
    for line in lines:
        if not line.strip() or _indent(line) != indent:
            continue
        match = re.match(r"^ *([A-Za-z0-9_-]+):(?: (.*))?$", line)
        if match and match.group(1) not in result:
            result[match.group(1)] = (match.group(2) or "").strip()
    return result


def job_block(relative, job):
    _, jobs = _child_block(read(relative).splitlines(), 0, "jobs")
    _, block = _child_block(jobs, 2, job)
    return block


def job_steps(block):
    steps, current = [], None
    for line in block:
        if _indent(line) == 6 and line.strip().startswith("- "):
            current = [line]
            steps.append(current)
        elif current is not None and (not line.strip() or _indent(line) > 6):
            current.append(line)
        elif current is not None and _indent(line) <= 4 and line.strip():
            current = None
    return steps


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
        # A hold is an autonomous disposition, never a request for a
        # human decision.
        self.assertNotIn("human decision", self.section)

    def test_gate_runs_from_main_never_from_the_candidate_branch(self):
        block = job_block(".github/workflows/build-publish.yml", "auto-merge")
        checkouts = [step for step in job_steps(block)
                     if any("actions/checkout@" in line for line in step)]
        # Exactly one checkout, explicitly main into its own path:
        # the candidate branch is never checked out in this write-
        # token job, so a branch modifying the gate cannot approve
        # itself.
        self.assertEqual(len(checkouts), 1)
        _, with_block = _child_block(checkouts[0], 8, "with")
        settings = _scalar_map(with_block, 10)
        self.assertEqual(settings.get("ref"), "main")
        self.assertEqual(settings.get("path"), "gate-main")
        self.assertEqual(settings.get("persist-credentials"), "false")
        # The invoked gate is that main copy, and no step invokes a
        # bare scripts/auto-merge-gate.py from a branch checkout.
        self.assertIn("python3 gate-main/scripts/auto-merge-gate.py",
                      self.section)
        self.assertNotIn("python3 scripts/auto-merge-gate.py", self.section)
        # Built-sha binding is unchanged by the gate's provenance.
        self.assertIn("BUILT_SHA: ${{ github.sha }}", self.section)
        self.assertIn('--match-head-commit "$BUILT_SHA"', self.section)

    def test_hold_comment_states_autonomous_disposition_and_retry(self):
        # Held means held: reason given, stays held, will not merge
        # or publish in this state, and a concrete retry path that
        # re-runs build + gate. No human-decision wording.
        self.assertIn("stays held", self.section)
        self.assertIn("will not merge or publish in this state",
                      self.section)
        self.assertIn("Retry path:", self.section)
        self.assertIn("re-runs the build and the gate from scratch",
                      self.section)

    def test_gate_crash_is_an_error_not_a_blank_hold(self):
        # A crashing/malformed gate decision must fail the job loudly
        # (exit 1 with a comment), not fall through to a hold comment
        # with blank reasons and exit 0.
        self.assertIn("gate failed to produce a valid decision",
                      self.section)
        self.assertIn('(.merge | type == "boolean")', self.section)


class AurDispatchTests(unittest.TestCase):
    def test_dispatch_is_a_separate_job_gated_on_pr_operation(self):
        workflow = read(".github/workflows/update-aur.yml")
        self.assertIn("dispatch-build:", workflow)
        self.assertIn("pr_operation == 'created'", workflow)
        daily = read(".github/workflows/daily-maintenance.yml")
        self.assertIn("reconcile-package-issues:", daily)

class ReviewBlockerWorkflowTests(unittest.TestCase):
    """R1 B2/M7: one blocked package isolates; upstream always runs;
    intake cache cannot prefix-collide across packages."""

    def test_one_review_block_excludes_only_that_package(self):
        workflow = read(".github/workflows/update-aur.yml")
        # No whole-job exit on a review result.
        self.assertNotIn('exit "$review_rc"', workflow)
        self.assertIn('review_rc" -eq 3', workflow)
        self.assertIn("not a block", workflow)
        self.assertIn('rm -rf -- "packages/$pkgbase"', workflow)
        self.assertIn('git checkout HEAD -- "packages/$pkgbase"', workflow)
        self.assertIn("EXCLUDED_PACKAGES", workflow)
        self.assertIn("excluded from this PR", workflow)
        # Kept list replaces the changed list the PR body loops over.
        self.assertIn('cp "$KEPT_PACKAGES" "$CHANGED_PACKAGES"', workflow)

    def test_daily_upstream_runs_even_if_aur_fails(self):
        daily = read(".github/workflows/daily-maintenance.yml")
        upstream = daily[daily.index("  check-upstream-releases:"):]
        upstream = upstream[:upstream.index("  reconcile-package-issues:")]
        self.assertIn("needs: update-aur", upstream)
        self.assertIn("if: always()", upstream)

    def test_intake_cache_key_uses_double_dash_delimiter(self):
        intake = read(".github/workflows/package-intake.yml")
        self.assertIn("arch-build-${{ needs.authorize.outputs.pkgbase }}--${{", intake)
        self.assertIn("arch-build-${{ needs.authorize.outputs.pkgbase }}--\n", intake)
        self.assertNotIn("arch-build-${{ needs.authorize.outputs.pkgbase }}-\n", intake)


if __name__ == "__main__":
    unittest.main()
