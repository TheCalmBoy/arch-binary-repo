# Arch package maintenance heartbeat

This Worker sends one UTC-daily `repository_dispatch` event (`daily-maintenance`) to GitHub Actions. It follows the heartbeat layout used by [proxy-collector](https://github.com/TheCalmBoy/proxy-collector), so routine maintenance does not depend on GitHub's best-effort `schedule:` trigger.

The repository's GitHub Actions workflow automatically deploys this Worker when files under `workers/maintenance-heartbeat/` change on `main`. Configure the repository Actions secrets `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`; the workflow can also be started manually from Actions.

## Configure and deploy

Set these in Cloudflare:

- `GITHUB_OWNER` — `TheCalmBoy` (plain-text variable, in `wrangler.toml`)
- `GITHUB_REPO` — `arch-binary-repo` (plain-text variable, in `wrangler.toml`)
- `GITHUB_DISPATCH_TOKEN` — Worker **secret** (`wrangler secret put GITHUB_DISPATCH_TOKEN`), never a plain-text variable: fine-grained GitHub token or GitHub App installation token with Contents: write on this repository only. It is used only to send repository dispatches.

The owner and repository values are prefilled in `wrangler.toml`; change them if this repository is moved.

Deploy with a narrowly scoped Cloudflare API token in `CLOUDFLARE_API_TOKEN`:

```sh
wrangler secret put GITHUB_DISPATCH_TOKEN
wrangler deploy
```

Then check `GET /health` and wait for the next 03:23 UTC cron run, or run **Daily package maintenance** manually in GitHub Actions. The event triggers one orchestrator workflow, which runs the AUR check and upstream release check in order. The Worker logs the date, event type, response status, and retry count only; it never logs the GitHub token.

The cron retries transient HTTP 429/5xx/network errors up to three times. Since a network timeout can occur after GitHub accepted a dispatch, both maintenance workflows use separate concurrency groups and their update operations are idempotent.
