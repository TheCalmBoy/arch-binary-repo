# Arch package AI router

This Worker is an optional, bounded repair helper. Deterministic version checks, checksum verification, package builds, signing, and publishing do not depend on it.

## Endpoints

- `GET /health` — public liveness response; returns no account details.
- `GET /v1/status` — requires `Authorization: Bearer <AI_ROUTER_AUTH>`. Queries each configured account's current UTC-day Workers AI usage and returns used/remaining Neurons, freshness time, and whether analytics is pending.
- `POST /v1/repair` — requires the same authorization. Accepts one bounded package-repair request and returns validated package-file replacements or a stable error. It cannot run commands or write to GitHub.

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

Supported `reason` values are `package_intake`, `build_repair`, and `upstream_change`. The body is limited to 96 KiB; package files and evidence have stricter per-field caps. The response is JSON with `status`, `summary`, `account_alias`, and `changes` containing complete file contents. The caller must validate paths again before applying the response.

## Account and usage configuration

The router supports five independent account slots. For each slot, configure these Worker secrets:

- `CF_ACCOUNT_ID_1` through `CF_ACCOUNT_ID_5`
- `CF_API_TOKEN_1` through `CF_API_TOKEN_5`

Each account token needs permission to invoke Workers AI and **Account Analytics Read**. Analytics is the usage source. The router queries the current UTC day and calculates `max(0, daily_cap - totalNeurons)` separately for each account. The default cap is 10,000 Neurons per account per day. Set `DAILY_NEURON_CAP_1` through `DAILY_NEURON_CAP_5` as Worker variables only when a particular account has a different allowance; otherwise the optional shared `DAILY_NEURON_CAP` default applies. The five account balances are never combined into one assumed balance.

After a successful or ambiguous inference, the Durable Object marks that account `analytics-pending`. It will not be selected again until a later analytics response shows usage has advanced. This avoids substituting a locally estimated usage number when Cloudflare's analytics is late. If all balances are unknown, pending, or exhausted, the router returns an error and the calling package task can be retried later.

The analytics query uses the Workers AI `aiInferenceAdaptiveGroups` dataset and `sum.totalNeurons`. Validate that query against each account during setup. If the schema, permission, or query fails, the router treats that account as unknown; it never treats a failed analytics query as zero usage.

## Secrets and deployment

Never commit account tokens or the GitHub-to-Worker bearer secret. Rotate any token that has been pasted into a chat or source file before using it here.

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

4. Set the five account IDs and five account tokens as Worker secrets. Use tokens scoped to their respective accounts, with only Workers AI invocation and Account Analytics Read.
5. Check `GET /health`, then call authenticated `GET /v1/status` and confirm all five accounts show a fresh analytics reading before enabling AI intake.

`wrangler deploy --dry-run` checks the bundle and Durable Object binding without deploying. The Worker logs request IDs, account aliases, and error categories only; do not add authorization headers, prompts, source files, or model output to logs.
