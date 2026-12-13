#!/usr/bin/env python3
"""Summarize AI router failures without exposing response content."""
import re
import json
import os
import sys
from pathlib import Path

ROUTER_ERRORS = {
    "all_accounts_unavailable",
    "analytics_unavailable",
    "invalid_account_configuration",
    "no_accounts_available",
    "no_configured_accounts",
    "request_in_progress",
}
ACCOUNT_ERRORS = {
    "account_busy",
    "analytics_pending",
    "analytics_stale",
    "analytics_unavailable",
    "capacity",
    "invalid_credentials",
    "invalid_model_json",
    "invalid_model_output",
    "invalid_model_response",
    "invalid_patch_content",
    "invalid_patch_path",
    "network_uncertain",
    "not_configured",
    "provider_error",
    "quota_exhausted",
    "request_deadline",
    "server_error",
    "insufficient_evidence",
}
ACCOUNT_ALIAS = re.compile(r"^account-[1-9][0-9]{0,2}$")


def summarize_failure(payload, http_status):
    try:
        status = str(int(http_status))
    except (TypeError, ValueError):
        status = "unknown"

    if payload is None:
        return f"AI router HTTP {status}: non-JSON error response"
    if not isinstance(payload, dict):
        return f"AI router HTTP {status}: invalid error response"

    error = payload.get("error")
    error = error if isinstance(error, str) and error in ROUTER_ERRORS else "unknown"
    retryable = payload.get("retryable") is True
    accounts = []
    if isinstance(payload.get("accounts"), list):
        for item in payload["accounts"]:
            if not isinstance(item, dict):
                continue
            alias = item.get("account")
            category = item.get("error")
            if (isinstance(alias, str) and ACCOUNT_ALIAS.fullmatch(alias) and
                    isinstance(category, str) and category in ACCOUNT_ERRORS):
                accounts.append(f"{alias}:{category}")

    account_summary = ",".join(accounts) if accounts else "none"
    return f"AI router HTTP {status}: {error}; retryable={str(retryable).lower()}; accounts={account_summary}"


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: ai_router_diagnostics.py RESPONSE_PATH HTTP_STATUS")
    try:
        response = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        response = None
    summary = summarize_failure(response, sys.argv[2])
    print(summary)
    diagnostics_path = os.environ.get("ROUTER_DIAGNOSTICS_PATH")
    if diagnostics_path:
        Path(diagnostics_path).write_text(summary + "\n", encoding="utf-8")
    step_summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary_path:
        with open(step_summary_path, "a", encoding="utf-8") as step_summary:
            step_summary.write("## AI router failure\n\n" + summary + "\n")
