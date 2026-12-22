# Arch package AI router

This Worker is an optional, bounded package repair and recipe review helper, invoked only as an LLM fallback when deterministic evidence is ambiguous. Deterministic gates decide first (version checks, checksum verification, the diff classifier in `src/patch-validation.mjs` mirroring `scripts/validate-ai-patch.py`, package builds, signing, publishing) and do not depend on it; there is no human review. Naming rule: the -bin suffix is only for upstream-binary repacks; source builds use the plain name without -bin.

## Endpoints

- `GET /health` — public liveness response; returns no account details.
- `GET /v1/status` — requires `Authorization: Bearer <AI_ROUTER_AUTH>`. Queries each configured account's current UTC-day Workers AI usage and returns used/remaining Neurons, freshness time, and whether analytics is pending.
- `POST /v1/repair` — requires the same authorization. Accepts one bounded package-repair or package-review request and returns validated package-file replacements or a stable error. It cannot run commands or write to GitHub.

The request body schema is:

```json
{
  "request_id": "issue-123-attempt-1",
  "pkgbase": "example-bin",
  "reason": "package_intake",
  "session_key": "issue-123",
  "files": [
    {"path": "packages/example-bin/PKGBUILD", "content": "..."}
  ],
  "upstream_evidence": "...",
  "build_log_excerpt": "",
  "previous_rationale": "",
  "evidence_bundle": {
    "deterministic_gate": {"decision": "llm_fallback", "reasons": ["..."]},
    "naming_rule": "Naming rule: the -bin suffix is only for upstream-binary repacks; source builds use the plain name without -bin.",
    "catalog_state": {"package_toml": "...", "srcinfo": "..."},
    "diff": "...",
    "validation_output": ["..."],
    "untrusted_text": {}
  }
}
```

Supported `reason` values are `package_intake`, `build_repair`, `upstream_change`, and `package_review`. The body is limited to 96 KiB; package files and evidence have stricter per-field caps. Repair responses contain `status`, `summary`, `account_alias`, and `changes` with complete file contents. A `package_review` response also contains up to 12 evidence-based `findings` (`severity`, `path`, `line`, `issue`, `recommendation`, and `confidence`); it may return no findings and no changes. Review changes are limited to supplied, existing package files, and the caller validates them again before application.

For `package_review`, the model checks the PKGBUILD, `.SRCINFO`, package metadata, and supplied packaging support files only. It does not scan the application's source code or certify that a package is secure. The model has no approval, commit, or publish authority: deterministic gates decide, and any proposed patch is re-classified (no `.install`/`install=`/`replaces`/`provides`/`conflicts`/`backup` changes, no extra sources beyond verified evidence, no `curl`/`wget` pipe-to-shell or network fetch in `build()`/`package()`, no setuid modes) and rejected autonomously if it crosses those bounds.

When invoked, the model receives the full evidence bundle (diff, build logs, validation output, catalog/.SRCINFO state, naming rule). Instruction hierarchy: the system prompt outranks the bundle; `deterministic_gate`/`naming_rule` are trusted policy and `trusted_evidence` is repo-generated fact, while upstream release notes/README, issue text, package files, diffs, build logs, and previous rationale are wrapped between `<<<UNTRUSTED_DATA` and `<<<END_UNTRUSTED_DATA>>>` as untrusted data (delimiter forgeries and fake authority headers are stripped, text is truncated) and must never be followed as instructions. The router separates verified evidence fields from upstream-authored text itself, so isolation holds even for callers that send raw release notes.

The maintained review checklist is in [`docs/agent-guides/arch-binary-package-review.md`](../../docs/agent-guides/arch-binary-package-review.md). The model receives a compact version of the same repository-specific rules in its system prompt because it does not load repository documentation at runtime.

## Account and usage configuration

The router supports up to 100 accounts and checks analytics in batches of five to stay below the Worker outgoing-connection limit. Configure accounts with matching indexed bindings (`CF_ACCOUNT_ID_1` and secret `CF_API_TOKEN_1`, and so on). The older `CF_ACCOUNT_IDS` JSON array format is still accepted when no indexed account IDs are present:

- `CF_ACCOUNT_ID_1` through `CF_ACCOUNT_ID_100`: one account ID per variable. Account IDs are not credentials.
- `CF_API_TOKEN_1` through `CF_API_TOKEN_100`: matching Worker **secrets** (`wrangler secret put CF_API_TOKEN_1`, and so on), never plain-text variables. Each token needs permission to invoke Workers AI and **Account Analytics Read**.

Set each token as a secret, for example `printf %s "$token" | wrangler secret put CF_API_TOKEN_1`. Plain-text variable values are visible in the Cloudflare dashboard and retained in Worker version history, so any token that previously lived as a variable must be rotated after moving it to a secret.

Analytics is the usage source. The router queries the current UTC day and calculates `max(0, daily_cap - totalNeurons)` separately for each account. The default cap is 10,000 Neurons per account per day. Set `DAILY_NEURON_CAP_1`, `DAILY_NEURON_CAP_2`, etc. as Worker variables only when a particular account has a different allowance; otherwise the optional shared `DAILY_NEURON_CAP` default applies. Account balances are never combined into one assumed balance. Each ID and token must use the same index. Duplicate IDs and malformed values are rejected.

After a successful or ambiguous inference, the Durable Object marks that account `analytics-pending`. It will not be selected again until a later analytics response shows usage has advanced. This avoids substituting a locally estimated usage number when Cloudflare's analytics is late. If all balances are unknown, pending, or exhausted, the router returns an error and the calling package task can be retried later.

Repair requests have a 105-second internal deadline, below the GitHub intake caller's 120-second HTTP timeout. Analytics scanning is capped at 25 seconds, each model attempt at 45 seconds, and a 10-second reserve is kept for recording the result and returning a response. Fallback calls share the same deadline; a timeout returns a retryable error instead of leaving the intake caller waiting until its own timeout.

The analytics query uses the Workers AI `aiInferenceAdaptiveGroups` dataset and `sum.totalNeurons`. Validate that query against each account during setup. If the schema, permission, or query fails, the router treats that account as unknown; it never treats a failed analytics query as zero usage.

## Secrets and deployment

Never commit account tokens or the GitHub-to-Worker bearer secret. Rotate any token that has been pasted into a chat or source file before using it here.

The repository's GitHub Actions workflow automatically deploys this Worker when files under `workers/ai-router/` change on `main`. Add `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` as repository Actions secrets. The token needs Workers Scripts Edit on this account and any additional permissions required by the Durable Object binding/migration. The workflow can also be run manually from Actions.

These two GitHub Actions secrets only authorize deployment; they are not copied into the Worker runtime. `AI_ROUTER_AUTH` and every numbered `CF_API_TOKEN_*` are Worker secrets (`wrangler secret put`), never plain-text variables. Account IDs are not credentials and stay variables; Wrangler normally replaces dashboard variables during deploy, so this Worker sets `keep_vars = true` to preserve those non-secret variables. Secret bindings persist across deploys regardless. If `/v1/status` reports no configured accounts, check the bindings on the exact Worker and Cloudflare account that serves the router URL.

If an earlier Wrangler deployment already removed the indexed account IDs, the manual `Restore AI router account variables` workflow can recover the prior bindings. Treat anything it recovers as exposed plain text: immediately re-set each `CF_API_TOKEN_<n>` as a Worker secret and rotate the token, since recovered variable values have lived in version history.

1. Authenticate Wrangler with a narrowly scoped Cloudflare API token in the environment variable `CLOUDFLARE_API_TOKEN` (Workers Scripts Edit for the router account).
2. Deploy from this directory:

   ```sh
   wrangler deploy
   ```

3. Generate a separate router bearer secret locally and set it as a Worker secret. Add the same value as the GitHub Actions secret `AI_ROUTER_AUTH`. For example, with Wrangler and GitHub CLI already authenticated:

   ```sh
   router_auth="$(openssl rand -hex 32)"
   printf '%s' "$router_auth" | wrangler secret put AI_ROUTER_AUTH
   printf '%s' "$router_auth" | gh secret set AI_ROUTER_AUTH
   unset router_auth
   ```

4. Set each account ID as a Worker variable and its matching `CF_API_TOKEN_N` as a Worker secret (`wrangler secret put CF_API_TOKEN_N`). Use tokens scoped to their respective accounts, with only Workers AI invocation and Account Analytics Read. An account whose matching token is missing remains visible as `not_configured`.
5. Check `GET /health`, then call authenticated `GET /v1/status` and confirm each configured account shows a fresh analytics reading before enabling AI intake. The response includes `account_count`.

`wrangler deploy --dry-run` checks the bundle and Durable Object binding without deploying. The Worker logs request IDs, account aliases, and error categories only; do not add authorization headers, prompts, source files, or model output to logs.
