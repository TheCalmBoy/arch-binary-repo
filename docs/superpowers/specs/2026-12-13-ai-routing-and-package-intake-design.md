# AI Routing and Package Intake Design


> **SUPERSEDED — historical document, do not follow this plan.**
> The current design is autonomous with no human review: deterministic
> evidence and hard validation gates decide what publishes, and an LLM is
> only a fallback that receives the full evidence bundle, with its patch
> re-validated deterministically before use. Where this document
> describes human approval, trusted-maintainer gates, naming rules, or
> any other process step, the current code and README win. Kept only as
> a record of the original 2026-12-13 design.

Status: historical — superseded; pipeline is autonomous, deterministic gates decide, LLM fallback only, no human review

## Intent

Make package requests start processing as soon as a trusted maintainer submits them, and use Cloudflare AI only when deterministic packaging checks cannot handle an upstream change. The repository is shared by friends who have dedicated five Cloudflare accounts to this project. The router should query each account's Workers AI analytics and use the reported neuron consumption to calculate its remaining daily allowance.

## Goals

- Start a new-package request immediately instead of waiting for the daily maintenance run.
- Preserve a deterministic path for release detection, version/checksum changes, recipe validation, package builds, signing, and publishing.
- Route bounded AI repair requests across five dedicated Cloudflare accounts, respecting each account's daily allowance.
- Keep Cloudflare credentials away from package builds and model prompts.
- Make failures visible and resumable without blocking deterministic updates.
- Use the existing proxy-collector pattern for reliable scheduled maintenance where appropriate.

## Non-goals

- Let AI choose whether an upstream release is genuine, pick an asset, approve its own changes, or publish directly.
- Give the model arbitrary shell, unrestricted web access, repository write credentials, or the package signing key.
- Rebuild the repository as a general-purpose autonomous agent platform.
- Treat prompt caching as guaranteed quota capacity.

## Constraints and known state

- The current repository builds packages with GitHub Actions, uses a disposable Arch container and unprivileged `makepkg` builder, separates signing/publishing credentials, and retains the prior signed repository state when a package build fails.
- AUR snapshot changes and GitHub release version/checksum changes are currently detected by separate scheduled workflows that open PRs. New packages are currently added locally with `scripts/add-aur-package.py`.
- There is no Cloudflare router, issue-form package intake, or `workers/` directory in this repository yet.
- The proxy-collector repository already uses a small Cloudflare heartbeat Worker to dispatch a `repository_dispatch` event to GitHub Actions because its GitHub scheduled runs stopped firing. Follow that directory and deployment convention for the maintenance heartbeat.
- The reference implementation is documented at [TheCalmBoy/proxy-collector](https://github.com/TheCalmBoy/proxy-collector), including `workers/proxy-pipeline-heartbeat`.
- Each Cloudflare account needs an account identifier plus an API token with the minimum permissions required to run the selected Workers AI model and read Account Analytics. Tokens are Worker secrets, never repository files or Action build variables.
- The router queries account-level Workers AI analytics for the current UTC day and derives remaining allowance from the configured daily limit (currently 10,000 Neurons/day on Workers Free). Analytics is the usage source; the router does not estimate accumulated neuron spend. A Durable Object holds atomic reservations while calls are in flight. After a successful call, the account enters an `analytics-pending` state and is not selected again until a later analytics reading shows its usage has advanced. This avoids assuming that delayed analytics means the call cost zero. Because the accounts are dedicated, an increase can be reconciled to router activity.
- GLM-4.7 Flash remains the initial model. The implementation must not assume cached-input discounts; it should record cache usage if the response reports it.
- Rotate any account token previously pasted into chat before loading it as a Worker secret.

## Approaches considered

1. **GitHub Actions holds all account keys.** This has the fewest components, but duplicates routing logic across workflows and places all provider credentials in GitHub Actions secrets.
2. **Cloudflare Worker router with SQLite-backed Durable Object.** The Worker keeps a dynamically sized account pool, queries per-account analytics, serializes budget reservations, handles fallback, and returns a bounded patch. GitHub Actions only holds one credential for calling the router. This matches the existing Worker layout and gives a single place for quota and retry policy. This is the selected approach.
3. **A separate general agent runner.** This adds broad tool access and state without helping the deterministic package path. It is out of scope.

## Services

- **Ticket tracker:** GitHub Issues with an `Add package` issue form and intake/status labels.
- **Git host:** The existing GitHub repository and its default branch.
- **Orchestrator:** GitHub Actions. An issue event starts package intake immediately; a `repository_dispatch` starts daily maintenance.
- **Runner:** Short-lived GitHub-hosted runners. Package builds continue in Arch containers as an unprivileged user. No Cloudflare or signing secrets enter build jobs.
- **AI router:** A Cloudflare Worker backed by one SQLite Durable Object for atomic reservations, idempotency, short-lived account health, and per-UTC-day accounting. SQLite-backed Durable Objects are available on Workers Free, subject to daily request/storage limits.
- **Maintenance trigger:** A small Cloudflare heartbeat Worker, following `proxy-collector/workers/proxy-pipeline-heartbeat`, dispatches a daily maintenance event. It does not choose package versions or edit recipes.
- **Observability:** GitHub Actions run summaries/artifacts and issue labels/comments. Worker logs include account aliases, status codes, and usage totals, but never tokens or full prompts.

## Tasks and runs

### Package intake

- **Trigger:** A trusted collaborator submits an `Add package` issue form. Maintainers can also start the task with `workflow_dispatch` for recovery.
- **Reads:** Issue fields; current package catalog; upstream release metadata; official upstream Arch packaging files when present; selected install instructions and archive metadata.
- **Does:** Validate requester permission and package name; reject duplicates; collect deterministic upstream facts; prefer an official upstream PKGBUILD, then use an AUR recipe as reference, then use a constrained recipe template. Invoke the AI router only when these deterministic paths cannot produce a candidate recipe or a packaging decision is needed. The model returns a structured, bounded patch for package files only.
- **Checks:** Verify source/checksum; compare `.SRCINFO` with the recipe; build and validate in the existing secretless Arch runner; inspect package metadata and archive paths; perform available smoke checks.
- **Writes:** A status update on the issue and a review PR for a new recipe or AI-authored structural change. A new package is not published until a maintainer merges the reviewed recipe; the normal main-branch build/publish run then publishes it.
- **Stops:** Duplicate request, untrusted requester, absent verifiable source, invalid patch, failed validation/build, or exhausted AI retries. These produce a clear issue update and do not publish.

### Binary package naming

- New package bases and published package names must end in `-bin`; this is the repository's naming convention for the binary package clients install and does not require upstream precompiled binaries. Recipes may build from source.
- Package acquisition metadata must record the recipe/source path (such as `aur-recipe` or `upstream-binary`) and must not infer prebuilt-versus-source-built behavior from the `-bin` name.
- AUR intake accepts only AUR package names whose package base ends in `-bin`. GitHub release intake validates the requested package base before collecting upstream evidence.
- Rename the existing Flectar package from `flectar-mail` to `flectar-mail-bin`. The new recipe declares the old name as provided, conflicting, and replaced so pacman can transition installed clients.
- During publication, remove packages listed in the new package's `replaces` metadata from the signed database and delete their old Release assets after the new database passes the existing verification step. Keep the existing recovery snapshot behavior for these removals.

### Daily maintenance and updates

- **Trigger:** The Cloudflare heartbeat Worker sends one `repository_dispatch` event per UTC day. Manual dispatch remains available.
- **Does:** Run deterministic AUR and upstream-release checks. Routine version/checksum-only changes can be committed after exact asset/checksum verification and build validation. If a change requires PKGBUILD behavior changes, AI may propose a patch, but it opens a review PR.
- **Writes:** A direct commit for a narrowly defined deterministic update; otherwise a review PR or an actionable failure report. A commit to the default branch starts the existing build/publish task.
- **Stops:** Missing asset/checksum, schema mismatch, network/API failure after bounded retries, or failed package checks. No AI call is required to identify an update or validate a checksum.

### AUR recipe review

- **Trigger:** Initial AUR package intake and any scheduled AUR snapshot update that changes tracked recipe files.
- **Input:** A bounded set of the PKGBUILD, `.SRCINFO`, package metadata, and existing package support files. File contents are untrusted data; the model ignores embedded instructions.
- **Does:** Report evidence-based security, correctness, reproducibility, dependency, and install/uninstall findings with file/line references. It may propose narrow high-confidence fixes to supplied existing files.
- **Does not:** Audit the upstream application's source code, certify the package as safe, approve its own changes, or publish anything.
- **Writes:** Findings and review status in the PR description. Suggested file changes are separately validated and remain subject to human review and the secretless build checks.
- **Failure:** If the router, analytics, or model is unavailable, continue deterministic AUR collection and explicitly mark AI review as deferred.

### AI repair

- **Trigger:** A package-intake or update run explicitly determines that a recipe-level change is needed, a deterministic build failure is classified as a likely recipe issue, or an AUR recipe is added/changed and needs review.
- **Input:** A fixed system prompt and tool schema followed by only the package recipe, selected upstream install/release evidence, and a concise build error. Issue text and upstream content are untrusted data.
- **Context reduction:** A deterministic packer selects relevant files and clips irrelevant changelog text. It never rewrites version strings, asset names, dependency names, or checksums. Stable instructions/tool definitions stay at the start of the prompt; package-specific evidence goes at the end for possible prefix reuse.
- **Authority:** The model may return structured findings and, for review/repair, a JSON patch limited to supplied existing files in `packages/<pkgbase>/`. It cannot run commands, choose arbitrary URLs to fetch, alter workflows/scripts, approve, commit, sign, or publish.
- **Limits:** One repair attempt plus at most one correction attempt. Each request has explicit input/output limits. No unbounded agent loop. If all accounts are exhausted or unavailable, defer the AI portion while deterministic work continues.
- **Afterward:** Apply the patch in a clean checkout, enforce the path/size policy, run recipe and package checks, and require human review for a new recipe or structural PKGBUILD change.

### Account routing and quota control

- The Worker stores one account ID and one dedicated token per account as secrets. It queries analytics for today's `totalNeurons` and derives remaining free allowance from the configured account cap.
- One Durable Object serializes reservations and idempotency by request ID. It reserves headroom before inference and records an account as pending after a completed or ambiguous call until analytics catches up. Analytics query shape should be validated against each account; a commonly used query reads `aiInferenceAdaptiveGroups` and `sum.totalNeurons`.
- Keep a request pinned to one account for session affinity; fail over only on a quota/dead-account condition or repeated capacity failure. Do not rotate accounts per request for cache hopes.
- A quota-exhausted account is skipped until the next UTC day. A temporary capacity failure gets bounded backoff. Invalid credentials disable only that account and report its alias.
- If analytics is too stale to establish safe headroom and the router cannot reconcile its own recent reservations, the AI call fails closed. Package checks and deterministic updates continue.
- Record cached token counts when present, but do not assume GLM-4.7 Flash receives a cached-input discount unless Cloudflare's model metadata and observed neuron usage confirm it.

## Failure handling and safeguards

- **Analytics lag or errors:** timestamp every reading; keep request reservations; never interpret an analytics failure as zero usage. Use other accounts only when their balances are independently known. If none are known, defer AI.
- **Quota versus capacity errors:** classify Cloudflare's daily-limit error separately from temporary out-of-capacity; avoid rapidly burning all accounts on a transient service issue. If a request times out after it may have reached inference, keep the account pending and reconcile before retrying there so a lost response does not trigger uncontrolled duplicate calls.
- **Concurrent/replayed triggers:** Durable Object idempotency keys plus GitHub concurrency groups prevent duplicate intake and conflicting publishes.
- **Repeated or abusive issue submissions:** check collaborator permission before calling the router; deduplicate by issue and package name; cap active requests per package and per requester.
- **Issue/upstream prompt injection:** validate the requester before any secret-bearing call; never check out an issue branch in the AI job; pass upstream text as quoted data; keep credentials out of prompts and build jobs; bound the Worker's endpoint and request body.
- **Bad AI patch:** strict JSON schema, path allowlist, patch-size limit, no arbitrary execution, bounded retries, deterministic validation, isolated build, human review for structural recipe changes.
- **Missing model or all accounts unavailable:** AI is optional; leave an issue/PR with the exact blocked reason and allow a later rerun.
- **Partial release publication:** preserve current signed-state restore behavior, verify downloadable database and signatures after upload, retain package assets until the new database is live, and provide a recovery runbook for inconsistent asset replacement.
- **Mutable external tooling:** pin GitHub Actions to reviewed commit SHAs and pin the Arch build image to a reviewed digest as a separate hardening change.

## Human re-entry and approval boundaries

- The requester can see intake state on the GitHub issue immediately.
- A maintainer reviews and merges new package recipes and AI-authored structural changes.
- Routine deterministic version/checksum updates can take the direct-commit path once all existing validation gates pass.
- A failed build, ambiguous upstream, stale quota state, or unavailable AI leaves a clear retry/manual-review path.

## Implementation defaults

- Treat each account as its own 10,000-Neuron daily cap unless its owner confirms a different limit. Account caps are independent, not a single fungible balance. `CF_ACCOUNT_IDS` is an ordered JSON list of up to 100 unique account IDs; token and optional cap suffixes correspond to list position. Query analytics in sequential batches of five.
- Refresh analytics before account selection and record the reading time. Never use a stale reading as if it were current. If a query fails, try another account only if that account has a fresh reading; if all accounts are stale or pending, defer AI while leaving deterministic tasks runnable.
- Require write-or-higher repository permission before package intake can call the router. Public issue text alone cannot reach a secret-bearing step.
- Authenticate GitHub-to-Worker calls with a dedicated secret sent only by the validated AI step; reject unrecognized routes, models, package paths, oversized bodies, and duplicate request IDs.
- Keep the intake trigger in GitHub Actions so issue submissions start immediately. Use the heartbeat Worker only for scheduled maintenance, following the proxy-collector dispatch pattern.

## References

- [Workers AI pricing and daily free allocation](https://developers.cloudflare.com/workers-ai/platform/pricing/)
- [Cloudflare API token permissions](https://developers.cloudflare.com/fundamentals/api/reference/permissions/) — Account Analytics Read is the read-only analytics permission.
- [Workers AI prompt caching](https://developers.cloudflare.com/workers-ai/features/prompt-caching/) — cache locality, session affinity, and cache-usage reporting.
- [Durable Objects pricing](https://developers.cloudflare.com/durable-objects/platform/pricing/) — SQLite-backed Durable Objects are available on Workers Free with included daily limits.
- [TheCalmBoy/proxy-collector README](https://github.com/TheCalmBoy/proxy-collector) — its `workers/proxy-pipeline-heartbeat` dispatches repository events because GitHub scheduled runs stopped firing for that project.
- [Workers AI analytics query example](https://cfhelp.guide/learn/workers-ai-usage-api/) — a non-Cloudflare reference for the `aiInferenceAdaptiveGroups` / `totalNeurons` query shape; implementation must validate the schema and permissions against each configured account.

## Builder review

This document was reviewed against the current repository workflows and the proxy-collector README. No separate agent review was requested; the primary agent checked the design for untrusted issue input, analytics lag, account races, AI failure, partial release publication, and secret separation.
