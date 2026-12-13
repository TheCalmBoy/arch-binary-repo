# Arch package AI router

This Worker is an optional, bounded package repair and recipe review helper. Deterministic version checks, checksum verification, package builds, signing, and publishing do not depend on it.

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
  "build_log_excerpt": ""
}
```

Supported `reason` values are `package_intake`, `build_repair`, `upstream_change`, and `package_review`. The body is limited to 96 KiB; package files and evidence have stricter per-field caps. Repair responses contain `status`, `summary`, `account_alias`, and `changes` with complete file contents. A `package_review` response also contains up to 12 evidence-based `findings` (`severity`, `path`, `line`, `issue`, `recommendation`, and `confidence`); it may return no findings and no changes. Review changes are limited to supplied, existing package files, and the caller validates them again before application.

For `package_review`, the model checks the PKGBUILD, `.SRCINFO`, package metadata, and supplied packaging support files only. It does not scan the application's source code or certify that a package is secure. Findings are suggestions for the human reviewer; the model has no approval, commit, or publish authority.

The maintained review checklist is in [`docs/agent-guides/arch-binary-package-review.md`](../../docs/agent-guides/arch-binary-package-review.md). The model receives a compact version of the same repository-specific rules in its system prompt because it does not load repository documentation at runtime.

## Account and usage configuration

The account count is driven by the ordered `CF_ACCOUNT_IDS` Worker secret, which must contain a JSON array of Cloudflare account IDs. The router supports up to 100 accounts and checks analytics in batches of five to stay below the Worker outgoing-connection limit. Each list position maps to a numbered token secret:

- `CF_ACCOUNT_IDS`: for example, `["0123456789abcdef0123456789abcdef","abcdef0123456789abcdef0123456789"]`
- `CF_API_TOKEN_1` for the first ID, `CF_API_TOKEN_2` for the second, and so on

Each account token needs permission to invoke Workers AI and **Account Analytics Read**. Analytics is the usage source. The router queries the current UTC day and calculates `max(0, daily_cap - totalNeurons)` separately for each account. The default cap is 10,000 Neurons per account per day. Set `DAILY_NEURON_CAP_1`, `DAILY_NEURON_CAP_2`, etc. as Worker variables only when a particular account has a different allowance; otherwise the optional shared `DAILY_NEURON_CAP` default applies. Account balances are never combined into one assumed balance. The token number always matches the account's position in `CF_ACCOUNT_IDS`; when changing the order, move the matching numbered tokens and per-account caps with it. Duplicate IDs and malformed lists are rejected.

After a successful or ambiguous inference, the Durable Object marks that account `analytics-pending`. It will not be selected again until a later analytics response shows usage has advanced. This avoids substituting a locally estimated usage number when Cloudflare's analytics is late. If all balances are unknown, pending, or exhausted, the router returns an error and the calling package task can be retried later.

The analytics query uses the Workers AI `aiInferenceAdaptiveGroups` dataset and `sum.totalNeurons`. Validate that query against each account during setup. If the schema, permission, or query fails, the router treats that account as unknown; it never treats a failed analytics query as zero usage.

## Secrets and deployment

Never commit account tokens or the GitHub-to-Worker bearer secret. Rotate any token that has been pasted into a chat or source file before using it here.

The repository's GitHub Actions workflow automatically deploys this Worker when files under `workers/ai-router/` change on `main`. Add `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` as repository Actions secrets. The token needs Workers Scripts Edit on this account and any additional permissions required by the Durable Object binding/migration. The workflow can also be run manually from Actions.

These two GitHub Actions secrets only authorize deployment; they are not copied into the Worker runtime. `AI_ROUTER_AUTH`, `CF_ACCOUNT_IDS`, and the numbered `CF_API_TOKEN_*` values must be set as Worker secrets. The deploy workflow does not upload or delete Worker secrets, so a normal deploy preserves them. If `/v1/status` reports no configured accounts, check the secrets on the exact Worker and Cloudflare account that serves the router URL.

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

4. Set the `CF_ACCOUNT_IDS` JSON array and the matching numbered account token secrets as Worker secrets. Use tokens scoped to their respective accounts, with only Workers AI invocation and Account Analytics Read. The list may contain 1–100 unique IDs; an account whose matching token is missing remains visible as `not_configured`.
5. Check `GET /health`, then call authenticated `GET /v1/status` and confirm each configured account shows a fresh analytics reading before enabling AI intake. The response includes `account_count`.

`wrangler deploy --dry-run` checks the bundle and Durable Object binding without deploying. The Worker logs request IDs, account aliases, and error categories only; do not add authorization headers, prompts, source files, or model output to logs.
