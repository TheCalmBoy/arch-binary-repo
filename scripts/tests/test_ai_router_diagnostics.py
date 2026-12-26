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
        self.assertTrue(summary.startswith(
            "AI router HTTP 503: all_accounts_unavailable; retryable=true; "
            "accounts=account-1:network_uncertain,account-2:analytics_unavailable"
        ))
        self.assertIn("states: 1x analytics_unavailable, 1x network_uncertain", summary)
        self.assertIn("guidance[analytics_unavailable]:", summary)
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
            written = details.read_text(encoding="utf-8").strip()
            self.assertTrue(written.startswith(expected), written)
            self.assertIn("guidance[analytics_pending]:", written)
            self.assertIn(expected, summary.read_text(encoding="utf-8"))
            self.assertNotIn("must not be copied", summary.read_text(encoding="utf-8"))


class GuidanceTests(unittest.TestCase):
    def test_explains_a_parked_fleet_from_validated_states(self):
        payload = {
            "error": "all_accounts_unavailable",
            "detail": "router prose that must not be echoed",
            "hint": "hint prose that must not be echoed",
            "next_utc_day_reset": "2026-12-14T00:00:00.000Z",
            "retryable": True,
            "accounts": [
                {"account": "account-1", "error": "analytics_pending",
                 "pending_since": "2026-12-13T22:00:00.000Z",
                 "explain": "explain prose that must not be echoed"},
                {"account": "account-2", "error": "analytics_pending",
                 "pending_since": "2026-12-13T22:00:00.000Z"},
            ],
        }
        summary = summarize_failure(payload, 503)
        self.assertIn("states: 2x analytics_pending", summary)
        self.assertIn("parked since: 2026-12-13T22:00:00.000Z", summary)
        self.assertIn("next_utc_day_reset: 2026-12-14T00:00:00.000Z", summary)
        self.assertIn("guidance[analytics_pending]: parked because a request outlived", summary)
        self.assertNotIn("must not be echoed", summary)

    def test_never_echoes_router_prose_or_unknown_states(self):
        payload = {
            "error": "all_accounts_unavailable",
            "detail": "token sk-live-ABC123 second line",
            "hint": "see https://internal.example/secret",
            "next_utc_day_reset": "not-a-timestamp",
            "accounts": [{"account": "account-1", "error": "totally_new_state",
                          "pending_since": "yesterday", "explain": "sk-live-ABC123"}],
        }
        summary = summarize_failure(payload, 503)
        for leaked in ("sk-live", "second line", "internal.example", "not-a-timestamp",
                       "totally_new_state", "yesterday"):
            self.assertNotIn(leaked, summary)

    def test_reports_parking_timestamps_only_when_valid(self):
        payload = {
            "error": "all_accounts_unavailable",
            "accounts": [{"account": "account-1", "error": "analytics_pending",
                          "pending_since": "2026-12-13T22:00:00.000Z"},
                         {"account": "account-2", "error": "account_busy",
                          "pending_since": "nonsense"}],
        }
        summary = summarize_failure(payload, 503)
        self.assertIn("parked since: 2026-12-13T22:00:00.000Z", summary)
        self.assertNotIn("nonsense", summary)



class MalformedAccountsTests(unittest.TestCase):
    def test_malformed_accounts_never_crash(self):
        for accounts in (5, "x", {"a": 1}, None, [{"error": []}], [None, 7]):
            summary = summarize_failure(
                {"error": "all_accounts_unavailable", "accounts": accounts}, 503)
            self.assertIn("accounts=none", summary)

    def test_non_finite_status_never_crashes(self):
        self.assertIn("unknown", summarize_failure({"accounts": []}, float("inf")))

if __name__ == "__main__":
    unittest.main()
