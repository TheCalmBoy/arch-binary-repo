import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import build_gate  # noqa: E402


# --- Minimal structural workflow parsing -------------------------------
# CI installs no YAML library, and substring checks pass on comments
# and dead branches (the exact failure these tests exist to prevent),
# so parse the indentation structure for the keys under test: jobs,
# their scalar keys, concurrency sub-keys, steps, and trigger paths.

def _indent(line):
    return len(line) - len(line.lstrip(" "))


def child_block(lines, indent, key):
    """(inline value, child lines) for `key:` at exactly `indent`."""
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


def scalar_map(lines, indent):
    """key -> inline value for mapping entries at exactly `indent`."""
    result = {}
    for line in lines:
        if not line.strip() or _indent(line) != indent:
            continue
        match = re.match(r"^ *([A-Za-z0-9_-]+):(?: (.*))?$", line)
        if match and match.group(1) not in result:
            result[match.group(1)] = (match.group(2) or "").strip()
    return result


def workflow_lines(relative):
    return (ROOT / relative).read_text(encoding="utf-8").splitlines()


def workflow_jobs(relative):
    """job name -> (scalar keys at job level, job child lines)."""
    _, jobs_block = child_block(workflow_lines(relative), 0, "jobs")
    jobs = {}
    for line in jobs_block:
        match = re.match(r"^  ([A-Za-z0-9_-]+):$", line)
        if match:
            _, block = child_block(jobs_block, 2, match.group(1))
            jobs[match.group(1)] = (scalar_map(block, 4), block)
    return jobs


def job_steps(job_block):
    """Step child-line groups, split on `- ` entries at step indent."""
    steps, current = [], None
    for line in job_block:
        if _indent(line) == 6 and line.strip().startswith("- "):
            current = [line]
            steps.append(current)
        elif current is not None and (not line.strip() or _indent(line) > 6):
            current.append(line)
        elif current is not None and _indent(line) <= 4 and line.strip():
            current = None
    return steps


def step_run_script(step):
    """Dedented `run: |` block scalar of a step, or ''."""
    value, block = child_block(step, 8, "run")
    if value is None:
        return ""
    body = [line for line in block if line.strip()]
    if not body:
        return value
    margin = min(_indent(line) for line in body)
    return "\n".join(line[margin:] if line.strip() else ""
                     for line in block).strip("\n")


class ValidationGateTests(unittest.TestCase):
    def test_packages_are_validated_before_they_reach_the_artifact_dir(self):
        source = (SCRIPTS / "build-package.sh").read_text(encoding="utf-8")
        validate_at = source.index('validate-package.py" "$pkgbase"')
        copy_at = source.index('cp "$package" "$output_dir/"')
        self.assertLess(validate_at, copy_at,
                        "a package must be validated before it is copied where upload-artifact can see it")

    def test_publish_requires_a_successful_build(self):
        keys, block = workflow_jobs(".github/workflows/build-publish.yml")["publish"]
        self.assertEqual(keys["needs"], "[catalog, build]")
        _, if_block = child_block(block, 4, "if")
        condition = " ".join(line.strip() for line in if_block)
        self.assertIn("needs.build.result == 'success'", condition)
        self.assertNotIn("!= 'cancelled'", condition)

    def test_deletion_only_publish_is_not_blocked_by_empty_matrix(self):
        # A deletion-only (or scripts/-only) change yields an empty
        # build matrix; publish must still run so the deterministic
        # planner can repo-remove zombies / refresh status, or decide
        # noop. Gating on has_packages left deleted packages in the
        # signed repository forever.
        _, block = workflow_jobs(".github/workflows/build-publish.yml")["publish"]
        _, if_block = child_block(block, 4, "if")
        condition = " ".join(line.strip() for line in if_block)
        self.assertNotIn("has_packages", condition)
        self.assertIn("github.ref == 'refs/heads/main'", condition)
        # Catalog failure must not masquerade as "nothing to publish",
        # and a failed/cancelled build must not publish a subset.
        self.assertIn("needs.catalog.result == 'success'", condition)
        self.assertIn("needs.build.result == 'skipped'", condition)
        # Artifact download is conditional on a non-empty matrix (an
        # empty one has no artifacts and download would fail publish),
        # but unconditional download failure still fails when built.
        downloads = [step for step in job_steps(block)
                     if any("actions/download-artifact@" in line
                            for line in step)]
        self.assertEqual(len(downloads), 1)
        self.assertEqual(scalar_map(downloads[0], 8).get("if"),
                         "needs.catalog.outputs.has_packages == 'true'")

    def test_cache_restore_never_crosses_packages(self):
        _, block = workflow_jobs(".github/workflows/build-publish.yml")["build"]
        caches = [step for step in job_steps(block)
                  if any("actions/cache@" in line for line in step)]
        self.assertEqual(len(caches), 1)
        _, with_block = child_block(caches[0], 8, "with")
        with_keys = scalar_map(with_block, 10)
        self.assertEqual(
            with_keys["key"],
            "arch-build-${{ matrix.pkgbase }}--"
            "${{ hashFiles(format('packages/{0}/.SRCINFO', "
            "matrix.pkgbase)) }}")
        _, restore_block = child_block(with_block, 10, "restore-keys")
        restore_keys = [line.strip() for line in restore_block if line.strip()]
        # Exactly this pkgbase's delimited prefix: no bare arch-build-
        # fallback (any package's cache, written by untrusted build()
        # code, restored into a signed build) and no prefix collision
        # with a longer pkgbase sharing this one's name as a prefix.
        self.assertEqual(restore_keys,
                         ["arch-build-${{ matrix.pkgbase }}--"])

    def test_publish_deploy_and_auto_merge_queue_instead_of_cancelling(self):
        jobs = workflow_jobs(".github/workflows/build-publish.yml")
        for name in ("publish", "deploy", "auto-merge"):
            with self.subTest(job=name):
                _, block = jobs[name]
                _, concurrency = child_block(block, 4, "concurrency")
                settings = scalar_map(concurrency, 6)
                # queue: max keeps up to 100 pending jobs FIFO; the
                # default single pending slot is cancelled/replaced by
                # a newer arrival, silently losing publish/merge work.
                self.assertEqual(settings.get("queue"), "max")
                self.assertNotEqual(settings.get("cancel-in-progress"),
                                    "true")
                self.assertTrue(settings.get("group"))


class WorkflowTimeoutTests(unittest.TestCase):
    def test_every_runnable_job_has_a_bounded_timeout(self):
        for relative in (".github/workflows/build-publish.yml",
                         ".github/workflows/test-python.yml",
                         ".github/workflows/daily-maintenance.yml"):
            for name, (keys, _) in workflow_jobs(relative).items():
                with self.subTest(workflow=relative, job=name):
                    if "uses" in keys:
                        # Reusable-workflow caller: timeout-minutes is
                        # not accepted here; the called workflow's own
                        # jobs must carry it (not this file's to set).
                        continue
                    self.assertIn("timeout-minutes", keys)
                    timeout = int(keys["timeout-minutes"])
                    self.assertGreaterEqual(timeout, 5)
                    # Well under the 360-minute default a hung or
                    # malicious build would otherwise burn.
                    self.assertLessEqual(timeout, 120)


class ShouldBuildContractTests(unittest.TestCase):
    def test_only_exit_1_skips_and_errors_fail_the_job(self):
        # Execute the workflow's actual decision snippet against a
        # fake should-build.py exit code: 0=build, 1=skip, 2=error,
        # anything else (crash) must fail, never silently skip.
        _, block = workflow_jobs(".github/workflows/build-publish.yml")["build"]
        snippets = [step_run_script(step) for step in job_steps(block)
                    if "should-build.py" in step_run_script(step)]
        self.assertEqual(len(snippets), 1)
        for code, expected_rc, expected_skip in [
                (0, 0, "skip=false"), (1, 0, "skip=true"),
                (2, 2, None), (42, 42, None)]:
            with self.subTest(should_build_exit=code), \
                    tempfile.TemporaryDirectory() as tmp:
                shim = Path(tmp) / "python3"
                shim.write_text('#!/bin/sh\nexit "$FAKE_EXIT"\n',
                                encoding="utf-8")
                shim.chmod(0o755)
                output = Path(tmp) / "github-output"
                output.touch()
                env = {
                    "PATH": tmp + os.pathsep + os.environ.get("PATH", ""),
                    "PKGBASE": "example-bin",
                    "REPO_BASE_URL": "https://example.invalid/repo",
                    "FORCE_BUILD": "false",
                    "GITHUB_OUTPUT": str(output),
                    "FAKE_EXIT": str(code),
                }
                result = subprocess.run(
                    ["bash", "-c", snippets[0]], env=env,
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, expected_rc,
                                 result.stdout + result.stderr)
                written = output.read_text(encoding="utf-8")
                if expected_skip is None:
                    self.assertNotIn("skip=", written)
                else:
                    self.assertIn(expected_skip, written)


class TestPythonTriggerTests(unittest.TestCase):
    def trigger_paths(self, event):
        _, on_block = child_block(
            workflow_lines(".github/workflows/test-python.yml"), 0, "on")
        _, event_block = child_block(on_block, 2, event)
        _, paths_block = child_block(event_block, 4, "paths")
        return [line.strip()[2:].strip("'\"")
                for line in paths_block if line.strip().startswith("- ")]

    def test_push_and_pull_request_cover_what_the_suite_reads(self):
        push, pull = self.trigger_paths("push"), \
            self.trigger_paths("pull_request")
        self.assertEqual(push, pull,
                         "push/PR path lists must not drift apart")
        for required in ("scripts/**", "packages/**", "workers/**",
                         "docs/**", ".github/workflows/**"):
            self.assertIn(required, push)


class DailyMaintenanceTests(unittest.TestCase):
    def test_reconcile_runs_after_update_jobs_even_on_failure(self):
        keys, block = workflow_jobs(
            ".github/workflows/daily-maintenance.yml"
        )["reconcile-package-issues"]
        # Needs both update jobs (no racing the work it reconciles)
        # and still sweeps when they fail.
        self.assertEqual(keys["needs"],
                         "[update-aur, check-upstream-releases]")
        self.assertEqual(keys["if"], "always()")
        self.assertIn("timeout-minutes", keys)

    def test_daily_runs_queue_instead_of_cancelling_pending(self):
        _, concurrency = child_block(
            workflow_lines(".github/workflows/daily-maintenance.yml"),
            0, "concurrency")
        settings = scalar_map(concurrency, 2)
        self.assertEqual(settings.get("queue"), "max")
        self.assertNotEqual(settings.get("cancel-in-progress"), "true")


class DigestConvergenceTests(unittest.TestCase):
    def test_the_publisher_stores_the_digest_the_gate_compares(self):
        source = (SCRIPTS / "generate-dashboard.py").read_text(encoding="utf-8")
        self.assertIn("build_gate.recipe_digest(folder)", source)
        self.assertNotIn("path.name != \"package.toml\"", source,
                         "a second digest definition drifts from the gate and rebuilds packages forever")

    def test_an_empty_base_url_means_nothing_published(self):
        self.assertIsNone(build_gate.published_entries(""))


class FailureModeTests(unittest.TestCase):
    def run_script(self, name, *arguments):
        return subprocess.run([sys.executable, str(SCRIPTS / name), *arguments],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def test_sync_aur_refuses_to_rewrite_every_recipe_on_a_bare_run(self):
        result = self.run_script("sync-aur.py")
        self.assertEqual(result.returncode, 1)
        self.assertIn("usage: sync-aur.py --all", result.stderr)

    def test_scripts_report_usage_instead_of_a_traceback(self):
        for name, expected in [
            ("should-build.py", "usage: should-build.py"),
            ("restore-previous.py", "usage: restore-previous.py"),
            ("generate-dashboard.py", "usage: generate-dashboard.py"),
            ("build-matrix.py", "usage: build-matrix.py"),
            ("select-artifact.py", "no release JSON"),
            ("package-intake.py", "usage: package-intake.py"),
        ]:
            with self.subTest(script=name):
                result = self.run_script(name)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn(expected, result.stderr + result.stdout)


if __name__ == "__main__":
    unittest.main()
