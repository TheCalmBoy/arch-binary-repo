import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.ai_router_diagnostics import summarize_failure


class RouterFailureSummaryTests(unittest.TestCase):
    def test_reports_only_known_error_categories_and_retryability(self):
        payload = {
            "error": "all_accounts_unavailable",
            "retryable": True,
            "accounts": [
                {"account": "account-1", "error": "network_uncertain"},
                {"account": "account-2", "error": "analytics_unavailable"},
            ],
            "model_output": "must not be printed",
        }
        summary = summarize_failure(payload, 503)
        self.assertEqual(
            summary,
            "AI router HTTP 503: all_accounts_unavailable; retryable=true; "
            "accounts=account-1:network_uncertain,account-2:analytics_unavailable",
        )
        self.assertNotIn("must not be printed", summary)

    def test_omits_unrecognized_values_instead_of_printing_them(self):
        payload = {
            "error": "token=secret-value",
            "retryable": "unknown",
            "accounts": [{"account": "user-data", "error": "secret-value"}],
        }
        self.assertEqual(
            summarize_failure(payload, 502),
            "AI router HTTP 502: unknown; retryable=false; accounts=none",
        )

    def test_handles_non_object_or_invalid_responses(self):
        self.assertEqual(summarize_failure(None, 502), "AI router HTTP 502: non-JSON error response")
        self.assertEqual(summarize_failure([], 502), "AI router HTTP 502: invalid error response")

    def test_handles_unexpected_json_types_without_echoing_them(self):
        payload = {"error": {"secret": "hidden"}, "retryable": True, "accounts": [{"error": []}]}
        self.assertEqual(
            summarize_failure(payload, 503),
            "AI router HTTP 503: unknown; retryable=true; accounts=none",
        )

    def test_cli_writes_safe_diagnostic_for_issue_comment_and_job_summary(self):
        script = Path(__file__).resolve().parents[1] / "ai_router_diagnostics.py"
        payload = {
            "error": "all_accounts_unavailable",
            "retryable": True,
            "accounts": [{"account": "account-1", "error": "analytics_pending"}],
            "raw": "must not be copied to either output",
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            response = root / "response.json"
            response.write_text(json.dumps(payload), encoding="utf-8")
            details = root / "router-diagnostics.txt"
            summary = root / "job-summary.md"
            environment = os.environ | {
                "ROUTER_DIAGNOSTICS_PATH": str(details),
                "GITHUB_STEP_SUMMARY": str(summary),
            }

            result = subprocess.run(
                [sys.executable, str(script), str(response), "503"],
                capture_output=True,
                text=True,
                check=False,
                env=environment,
                timeout=10,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            expected = "AI router HTTP 503: all_accounts_unavailable; retryable=true; accounts=account-1:analytics_pending"
            self.assertEqual(details.read_text(encoding="utf-8").strip(), expected)
            self.assertIn(expected, summary.read_text(encoding="utf-8"))
            self.assertNotIn("must not be copied", summary.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
