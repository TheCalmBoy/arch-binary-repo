# AI Routing and Package Intake Implementation Plan


> **SUPERSEDED — historical document, do not follow this plan.**
> The current design is autonomous with no human review: deterministic
> evidence and hard validation gates decide what publishes, and an LLM is
> only a fallback that receives the full evidence bundle, with its patch
> re-validated deterministically before use. Where this document
> describes human approval, trusted-maintainer gates, naming rules, or
> any other process step, the current code and README win. Kept only as
> a record of the original 2026-12-13 design.

> **For agentic workers:** Use `superpowers:executing-plans` to implement this plan task by task. The user selected native execution by the primary agent; do not delegate.

**Goal:** Add immediate trusted package intake, deterministic scheduled maintenance, and a bounded Cloudflare AI router with a dynamically sized account pool.

**Architecture:** GitHub Actions receives issue-form requests and runs deterministic collection/build steps. A Cloudflare Worker with a SQLite-backed Durable Object queries per-account Workers AI analytics, serializes requests, and calls GLM-4.7 Flash only for bounded recipe repair. A separate heartbeat Worker sends the daily maintenance `repository_dispatch`, following the proxy-collector layout.

**Tech Stack:** GitHub Actions, Python standard library, Arch Linux `makepkg`, Cloudflare Workers JavaScript modules, Wrangler, SQLite-backed Durable Objects, Cloudflare Workers AI REST API and GraphQL Analytics API.

**Spec:** `docs/superpowers/specs/2026-12-13-ai-routing-and-package-intake-design.md`

## Global Constraints

- Keep the package build runner unprivileged and free of Cloudflare credentials, repository write credentials, and the repository signing key.
- Store Cloudflare account tokens as numbered Worker secrets, with count and order driven by an ordered `CF_ACCOUNT_IDS` JSON secret of up to 100 unique IDs; require Workers AI access and Account Analytics Read.
- Query account analytics in batches of five, with at most 100 configured accounts.
- Require every package base and published package name to end in `-bin` as this repository's output-package naming convention; recipes may build from source. Preserve a pacman migration path for the existing Flectar package rename.
- Query each account's current UTC-day Neuron total and derive remaining allowance from that account's configured cap; never infer that an analytics error means zero usage.
- Use Durable Object reservations while inference is in flight; mark an account `analytics-pending` after a call and do not select it again until analytics advances.
- Treat issue bodies and upstream content as untrusted; allow AI patches only under `packages/<pkgbase>/` with bounded input/output and at most one correction attempt.
- New package recipes and AI-authored structural PKGBUILD changes require a human-reviewed PR; exact deterministic version/checksum-only updates may take the direct-commit path after validation.
- If AI or analytics is unavailable, deterministic checks continue and the AI-specific work is reported as deferred.
- Do not add or run tests unless the user asks to test or verify implementation.

## Review Focus

- Stale or failed analytics must block account selection when there is no fresh balance; the implementation and runbook must state that stale values are unknown.
- Duplicate or concurrent request IDs must not trigger duplicate inferences; the Durable Object state transition must reserve one call and preserve idempotency.
- Quota exhaustion (`3036`), temporary capacity (`3040`), and invalid credentials must take distinct bounded paths; the router error mapping must preserve the cause.
- Public/non-write issue authors and malformed or out-of-scope AI patches must be rejected before they reach a secret-bearing or repository-write step.
- A partial Release upload must be detectable and recoverable from the prior signed state; document the recovery sequence and verify the fetched database signature after upload.

## File map

- `workers/ai-router/src/index.js` — authenticated repair/review endpoint, analytics queries, Workers AI calls, response normalization, and provider error classification.
- `workers/ai-router/wrangler.toml` — Worker entrypoint, SQLite Durable Object binding, migration, and limits.
- `workers/ai-router/README.md` — required Worker secrets, deploy steps, GraphQL permission/query notes, and operational behavior.
- `workers/maintenance-heartbeat/worker.js` — daily cron that dispatches the maintenance event to the configured GitHub repository.
- `workers/maintenance-heartbeat/wrangler.toml` — heartbeat Worker and cron configuration.
- `workers/maintenance-heartbeat/README.md` — GitHub repository/token setup and dispatch troubleshooting.
- `.github/ISSUE_TEMPLATE/add-package.yml` — structured package request form.
- `.github/workflows/package-intake.yml` — permission-checked, immediate issue intake and review-PR creation.
- `.github/workflows/update-aur.yml` — AUR/manual maintenance triggers and safe handling of recipe snapshot changes.
- `.github/workflows/check-upstream-releases.yml` — daily maintenance dispatch support and exact deterministic update behavior.
- `scripts/package-intake.py` — validate request fields, gather bounded upstream evidence, choose existing official/AUR recipe references, and prepare a package candidate.
- `scripts/catalog.py`, `scripts/add-aur-package.py`, `scripts/generate-dashboard.py`, and `scripts/validate-package.py` — enforce output naming and report recipe acquisition without inferring build method from `-bin`.
- `scripts/validate-ai-patch.py` — enforce router response shape, package path allowlist, and patch size before application.
- `scripts/request-ai-package-review.py` — send bounded AUR recipe files to the router, apply locally validated suggestions, and produce a PR-ready findings report.
- `scripts/check-upstream-releases.py` — keep exact version, tag, asset, checksum, and metadata updates limited to configured fields.
- `scripts/publish-repository.sh` or a focused helper — add post-upload signature/database verification and recovery handling without changing package-signing boundaries.
- `README.md` — issue-form onboarding, direct-commit versus PR behavior, router/heartbeat setup, and failure recovery.
- `packages/flectar-mail-bin/` — renamed Flectar package with pacman `provides`/`conflicts`/`replaces` metadata.
- `scripts/publish-repository.sh` and `.github/workflows/build-publish.yml` — remove replaced packages from the signed database and, after database verification, from the Release assets.

## Tasks

### Task 1: Implement the Cloudflare AI router

**Files:** `workers/ai-router/src/index.js`, `workers/ai-router/src/state.js`, `workers/ai-router/wrangler.toml`, `workers/ai-router/README.md`.

**Interface:** `POST /v1/repair` accepts an authenticated JSON request containing `request_id`, `pkgbase`, `reason`, `files`, `upstream_evidence`, and `build_log_excerpt`. It returns either `{status:"ok", patch:[...] , account_alias}` or a stable error code such as `analytics_pending`, `all_accounts_limited`, `provider_unavailable`, or `invalid_request`. No account token is returned.

- [ ] Implement request authentication, strict request/schema/size limits, fixed model allowlist, and redacted logging.
- [ ] Implement one SQLite Durable Object that stores per-account analytics snapshots, in-flight reservations, analytics-pending state, idempotency records, and bounded account health.
- [ ] Parse the ordered `CF_ACCOUNT_IDS` JSON list (1–100 unique 32-character hex IDs); map positions to `CF_API_TOKEN_<n>` and optional `DAILY_NEURON_CAP_<n>` settings, and expose missing tokens as `not_configured`.
- [ ] Query each configured account's UTC-day Workers AI Neuron total in sequential batches of five using its token and account ID; require fresh known usage before inference and calculate remaining allowance from a per-account 10,000-Neuron default cap.
- [ ] Select an account with a fresh balance; keep a repair run pinned when possible; distinguish quota `3036`, temporary capacity `3040`, authentication failures, and ambiguous network timeouts.
- [ ] After a completed or ambiguous call, retain a reservation/pending marker until a later analytics read shows the account total advanced. If all accounts are pending, limited, or unknown, return a deferrable result instead of guessing.
- [ ] Send fixed system instructions and tool schema first, selected package evidence second, use a stable session-affinity identifier, enforce output-token limits, and return a structured repair patch or recipe-review findings with optional edits.
- [ ] Run `npx wrangler deploy --dry-run` from `workers/ai-router`; inspect the generated bundle and bindings.

### Task 2: Add reliable scheduled maintenance dispatch

**Files:** `workers/maintenance-heartbeat/worker.js`, `workers/maintenance-heartbeat/wrangler.toml`, `workers/maintenance-heartbeat/README.md`, `.github/workflows/update-aur.yml`, `.github/workflows/check-upstream-releases.yml`.

**Interface:** The heartbeat sends `POST /repos/{owner}/{repo}/dispatches` with event type `daily-maintenance`. The update workflows listen to this type plus manual dispatch; GitHub's scheduled cron is removed as the required trigger.

- [ ] Implement a daily UTC cron handler that sends the repository dispatch using a dedicated Worker secret and logs only status/repository/event type.
- [ ] Add bounds for GitHub API timeouts, retry/backoff, and non-success responses; expose a non-secret health endpoint for deployment checks.
- [ ] Update both maintenance workflows to accept the event and keep their current deterministic behavior.
- [ ] Run `npx wrangler deploy --dry-run` from the heartbeat Worker directory and verify workflow event filters by inspection.

### Task 3: Add immediate package intake

**Files:** `.github/ISSUE_TEMPLATE/add-package.yml`, `.github/workflows/add-package.yml`, `scripts/package-intake.py`, `scripts/validate-ai-patch.py`.

**Interface:** An issue form collects package name, upstream URL/repository, intended distribution/source, and optional platform/install notes. An authorized request produces a status comment and, on success, a branch/PR containing only the candidate package recipe.

- [ ] Define required issue fields and an `add-package` label, with no free-form command or workflow input.
- [ ] Trigger intake immediately on issue creation; use a read-only permission check to require write-or-higher before any AI-router credential is loaded.
- [ ] Deduplicate by issue number and normalized `pkgbase`; refuse already tracked package bases and cap active requests per package/requester.
- [ ] Implement deterministic request parsing and bounded upstream collection. Prefer an official upstream PKGBUILD, then use AUR as reference, then use constrained templates; do not execute fetched PKGBUILDs during collection.
- [ ] Restrict fetches to HTTPS; reject localhost, private/reserved IPs, and redirects to those ranges; enforce response-size and timeout limits to prevent an issue URL from turning the runner into an SSRF/download sink.
- [ ] Call the router only when deterministic recipe inputs are insufficient; validate response schema, path allowlist, and patch size before applying it.
- [ ] Require the issue-selected package base to end in `-bin`; for AUR intake, also require it to match the selected AUR package base.
- [ ] For AUR intake, send bounded recipe and existing support files to the `package_review` reason; include findings and review status in the PR body, and report router failures as deferred without blocking deterministic import.
- [ ] Run existing source, `.SRCINFO`, package build, archive-path, metadata, and signature-independent checks in secretless jobs; open a review PR for a new recipe or AI structural change.
- [ ] Update the issue with queued/running/review-needed/failed status and exact retry guidance; verify trigger and permission logic by inspecting workflow expressions and job permissions.

### Task 4: Make deterministic upstream updates direct and safe

**Files:** `.github/workflows/check-upstream-releases.yml`, `scripts/check-upstream-releases.py`, with related README updates.

- [ ] Keep release asset names, release tags, exact checksum-manifest entries, and configured `.SRCINFO` fields as deterministic gates.
- [ ] Add a protected direct-commit route only for version/tag/source/checksum metadata changes; run recipe validation and a secretless package build before committing.
- [ ] Keep AUR recipe snapshot changes and any AI-authored PKGBUILD behavior change in review PRs; run the bounded AI recipe review on changed AUR snapshots and include the report in the PR body.
- [ ] Dispatch the existing build/publish workflow after an automated direct commit using an explicitly scoped Actions permission/event so the new commit is built and published.
- [ ] Verify that upstream API/network failures stop before committing and report the package requiring attention.

### Task 5: Harden and document publishing recovery

**Files:** `scripts/publish-repository.sh` or a focused helper, `.github/workflows/build-publish.yml`, `README.md`.

- [ ] Preserve the current pre-publication restore and package-signature checks.
- [ ] After upload, fetch the remote database and signature, verify the signature, compare package filenames/status, and fail the run if they disagree.
- [ ] Retain package assets until the database update succeeds; document the manual recovery path for a partial multi-asset Release update.
- [ ] Pin third-party Actions to reviewed commit SHAs and the Arch image to a reviewed digest as a separate hardening change in the same patch set only if those versions can be verified.
- [ ] Document all non-secret setup values, Worker secret names, GitHub secrets/permissions, trusted issue submitter policy, daily quota behavior, and troubleshooting.

### Task 7: Enforce the binary package naming policy

**Files:** `.github/ISSUE_TEMPLATE/add-package.yml`, `scripts/package-intake.py`, `scripts/add-aur-package.py`, `scripts/catalog.py`, `scripts/validate-package.py`, `scripts/publish-repository.sh`, `.github/workflows/build-publish.yml`, `packages/flectar-mail/`, `README.md`, and the spec.

**Interface:** Issue-selected package bases, catalog entries, and produced package names must use the `-bin` suffix. Renamed packages declare pacman transition metadata; the publisher removes the replaced package from the repository database and then removes its flat Release assets after the new signed database is verified.

- [ ] Validate `-bin` for the issue package base, AUR package base, catalog `pkgbase`, each output `pkgname`, and built `.PKGINFO`.
- [ ] Rename `packages/flectar-mail/` to `packages/flectar-mail-bin/`; set `pkgname=flectar-mail-bin`, keep the upstream `.deb` source unchanged, and provide the old name at the current package version while declaring its conflict and replacement.
- [ ] Have the publisher extract replacement names from the built `.PKGINFO` and remove those old package names and files from the signed database directory.
- [ ] Use the existing post-verification Release cleanup to delete retired package and signature assets after the new database signature verifies.
- [ ] Update the issue form and README so they describe a no-clone issue request, variable package names ending in `-bin`, and the one-time Flectar package rename.
- [ ] Review the diff, check shell/Python syntax and workflow structure, and record the manual package-renaming consequence in the release notes.

### Task 6: Prepare deployment and repository integration

**Files:** all files above; deployment commands in each Worker README.

- [ ] Compare the current workspace with `TheCalmBoy/arch-binary-repo` and continue in a real checkout of that repository; preserve the design and plan documents.
- [ ] Inspect existing Wrangler authentication without printing credential values. Do not place the supplied Cloudflare token in source, shell history, process arguments, or logs.
- [ ] Deploy the router only after the five per-account IDs/tokens and router authentication secret have been added as Worker secrets; deploy heartbeat after its GitHub dispatch secret and target repository are configured.
- [ ] If any required credential or account configuration is unavailable, leave deploy-ready code and report the exact setup action without exposing secrets.
- [ ] Push the completed implementation to the already authorized GitHub repository after reviewing the diff and confirming the correct remote.

## Plan self-review

- **Spec coverage:** Intake, scheduled trigger, five-account analytics routing, reservations/pending behavior, bounded patches, deterministic direct updates, human review boundary, secret isolation, publishing recovery, and deployment setup each map to a task above.
- **No tests:** No test files will be added or test commands run under the current instruction. Verification is limited to Wrangler dry runs, static workflow inspection, diff review, and deployment checks.
- **Failure focus:** Analytics staleness, concurrency/idempotency, quota versus capacity, untrusted issue input, invalid AI patches, and partial release publication each have an owning task and a named manual verification.
- **Scope:** This plan retains the existing build/publish architecture and changes only the triggers, intake path, router, and explicit recovery/hardening points. The `-bin` suffix names the binary output package; source builds remain allowed.
