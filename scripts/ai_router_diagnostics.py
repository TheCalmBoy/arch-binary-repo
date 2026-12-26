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
SAFE_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")

GUIDANCE = {
    "analytics_pending": (
        "parked because a request outlived its flight window and the Cloudflare usage "
        "counter has not advanced, so the router cannot prove whether it was billed; "
        "it clears when the counter advances or at the next UTC day reset"
    ),
    "analytics_stale": "the usage snapshot is older than 120 seconds, so spend cannot be verified",
    "analytics_unavailable": "the Cloudflare usage API did not answer, so spend cannot be verified",
    "account_busy": "another request holds this account",
    "capacity": "the provider refused capacity",
    "quota_exhausted": "the daily neuron cap is reached",
    "invalid_credentials": "the account id or token was rejected",
    "invalid_account_configuration": "the configured account ids or tokens are malformed",
    "invalid_model_json": "the model returned malformed JSON",
    "invalid_model_output": "the model output failed schema validation",
    "invalid_patch_content": "the returned patch content was rejected",
    "invalid_patch_path": "the returned patch touched a disallowed path",
    "network_uncertain": "the connection failed after the request may have been billed",
    "provider_error": "the provider returned an error",
    "request_deadline": "the request ran out of time",
    "request_in_progress": "an earlier request with this id is still running",
    "not_configured": "the account has no id or token configured",
    "no_configured_accounts": "the router has no Cloudflare accounts configured",
    "insufficient_evidence": "the model judged the supplied evidence insufficient",
}


def safe_timestamp(value):
    return value if isinstance(value, str) and SAFE_TIMESTAMP.fullmatch(value) else ""


def summarize_failure(payload, http_status):
    try:
        if isinstance(http_status, bool):
            raise ValueError("boolean status")
        status = str(int(http_status))
    except (TypeError, ValueError, OverflowError):
        status = "unknown"

    if payload is None:
        return f"AI router HTTP {status}: non-JSON error response"
    if not isinstance(payload, dict):
        return f"AI router HTTP {status}: invalid error response"

    error = payload.get("error")
    error = error if isinstance(error, str) and error in ROUTER_ERRORS else "unknown"
    retryable = payload.get("retryable") is True
    raw_accounts = payload.get("accounts")
    account_items = raw_accounts[:1000] if isinstance(raw_accounts, list) else []
    accounts = []
    if True:
        for item in account_items:
            if not isinstance(item, dict):
                continue
            alias = item.get("account")
            category = item.get("error")
            if (isinstance(alias, str) and ACCOUNT_ALIAS.fullmatch(alias) and
                    isinstance(category, str) and category in ACCOUNT_ERRORS):
                accounts.append(f"{alias}:{category}")

    account_summary = ",".join(accounts) if accounts else "none"
    summary = f"AI router HTTP {status}: {error}; retryable={str(retryable).lower()}; accounts={account_summary}"

    extras = []
    counts, parked = {}, set()
    for item in account_items:
        if not isinstance(item, dict):
            continue
        category = item.get("error")
        if isinstance(category, str) and category in ACCOUNT_ERRORS:
            counts[category] = counts.get(category, 0) + 1
        since = safe_timestamp(item.get("pending_since", ""))
        if since:
            parked.add(since)
    if counts:
        extras.append("states: " + ", ".join(f"{count}x {kind}" for kind, count in sorted(counts.items())))
    if parked:
        extras.append("parked since: " + ", ".join(sorted(parked)[:5]))
    reset = safe_timestamp(payload.get("next_utc_day_reset", ""))
    if reset:
        extras.append("next_utc_day_reset: " + reset)
    for kind in sorted(counts):
        guidance = GUIDANCE.get(kind)
        if guidance:
            extras.append(f"guidance[{kind}]: {guidance}")
    return "\n".join([summary] + extras)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: ai_router_diagnostics.py RESPONSE_PATH HTTP_STATUS")
    try:
        response = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        response = None
    summary = summarize_failure(response, sys.argv[2])
    print(summary)
    # Diagnostics must never mask the failure they describe.
    for path, mode, text in (
            (os.environ.get("ROUTER_DIAGNOSTICS_PATH"), "w", summary + "\n"),
            (os.environ.get("GITHUB_STEP_SUMMARY"), "a",
             "## AI router failure\n\n" + summary + "\n")):
        if not path:
            continue
        try:
            with open(path, mode, encoding="utf-8") as stream:
                stream.write(text)
        except OSError as error:
            print(f"could not write router diagnostics: {error}", file=sys.stderr)
