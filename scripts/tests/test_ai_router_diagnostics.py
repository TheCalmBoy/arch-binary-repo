import unittest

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


if __name__ == "__main__":
    unittest.main()
