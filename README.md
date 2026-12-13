# Personal Arch Linux Binary Repository

This repository builds x86_64 Arch packages and publishes the signed pacman repository as assets on a fixed GitHub Release. GitHub Pages serves a small status dashboard; package downloads use GitHub Releases so they do not consume the Pages bandwidth quota.

## What it automates

- Imports an AUR package by name without running its PKGBUILD.
- Accepts immediate package requests through a GitHub issue form from repository collaborators with write access.
- Checks AUR snapshots daily and opens a pull request when a recipe changes. Exact GitHub release version/checksum updates are built in an isolated Arch job and committed directly only after the clean build succeeds.
- Builds each changed package in its own short-lived Arch Linux container as an unprivileged user, with no GitHub token or signing key available to the package build.
- Continues other package builds if one fails. Successful updates can publish while failed packages retain their prior published version.
- Validates package metadata and archive paths, signs successful packages, updates the repo database, uploads package assets to a fixed GitHub Release, and deploys the small dashboard to GitHub Pages.
- Skips a build when its committed recipe hash matches the published status record.

The project intentionally does not guess how to turn any arbitrary upstream release into a correct Arch package. A package name alone does not say where its binary lives, how it should be installed, which shared libraries it needs, or how the upstream verifies releases. Use a reviewed AUR PKGBUILD or maintain a custom PKGBUILD for those cases. The current build path supports dependencies available from the standard Arch repositories; packages depending on other AUR packages need those dependencies packaged separately before they can build.

## First-time setup

1. Create a **public** GitHub repository from these files. GitHub Pages is used only for the small dashboard and is available on GitHub Free for public repositories. In **Settings → Pages**, choose **GitHub Actions** as the publishing source. Pacman downloads packages and database files from GitHub Release assets.
2. Create a dedicated GPG signing key for this repository. Store the private key in the Actions secret `REPO_GPG_PRIVATE_KEY` and its full key ID in the Actions variable `REPO_GPG_KEY_ID`. The workflow expects an unattended key; use a key dedicated to this repo, keep it out of the source tree, and protect the GitHub account and repository settings. Do not reuse your personal signing key.
3. Optionally add the Actions variables `REPO_NAME` (default: `myrepo`), `REPO_RELEASE_TAG` (default: `repository`), and `REPO_BASE_URL` (defaults to `https://github.com/OWNER/REPOSITORY/releases/download/repository`). `REPO_NAME` is the pacman section name; `REPO_RELEASE_TAG` is the stable release tag that holds repository assets. `REPO_BASE_URL` can override the default asset URL.
4. Confirm the repository's default branch is named `main`, or update the workflow branch filters to match it. Allow Actions to create pull requests: **Settings → Actions → General → Workflow permissions → Read and write permissions**. Package build jobs get read-only access; the publishing job gets write access to update the fixed Release, and the AUR update workflow requests write access to open review PRs.
5. Add a reviewed package, then merge it to `main`. The first successful workflow publishes the package repository.
6. Deploy the optional AI router and maintenance heartbeat using the instructions in [`workers/ai-router/README.md`](workers/ai-router/README.md) and [`workers/maintenance-heartbeat/README.md`](workers/maintenance-heartbeat/README.md). Configure `AI_ROUTER_URL` as a repository variable and `AI_ROUTER_AUTH` as an Actions secret before enabling GitHub release package intake.

For example, create an unattended dedicated key locally and upload the private export directly to GitHub Secrets with the GitHub CLI (the key is never written to this repository):

```bash
gpg --batch --pinentry-mode loopback --passphrase '' \
  --quick-generate-key 'Personal Arch Repository' ed25519 sign 0
gpg --list-secret-keys --keyid-format long
gpg --armor --export-secret-keys FULL_KEY_ID | gh secret set REPO_GPG_PRIVATE_KEY
gh variable set REPO_GPG_KEY_ID --body FULL_KEY_ID
```

The private key has no passphrase because repository signing runs unattended. Treat the Actions secret as a production signing credential: restrict repository administration, keep the workflow off untrusted pull request events, and rotate the key if it is exposed. The private key is imported only in the publisher job after package builds finish. Package signing remains required for pacman clients.

## Add an AUR package

Run this locally from a clone of the repository:

```bash
python3 scripts/add-aur-package.py package-name
```

The helper downloads the AUR snapshot but does not execute it. Review `PKGBUILD`, `.SRCINFO`, patches, install scripts, and source URLs/checksums. Then commit the new `packages/<pkgbase>/` directory. The daily update workflow creates a review PR when the tracked AUR recipe changes; merge after reviewing the diff. Recipe PRs do not get signing secrets and are not built before merge.

The catalog's optional `acquisition` field sets the dashboard category to `upstream-binary`, `aur-binary`, `aur-source`, `github-source`, or `custom`. The AUR import helper guesses `aur-binary` only for package bases ending in `-bin`; correct that metadata when the PKGBUILD uses another naming convention. This label is descriptive and does not change the PKGBUILD build behavior.

## Request a package through GitHub

Open **Issues → Add a package**. AUR requests import the current PKGBUILD snapshot without executing it. For GitHub releases, the workflow uses a matching AUR PKGBUILD as a reference when one exists, otherwise it starts from a small recipe skeleton. It requires an exact attached asset, hashes that download, and gives the evidence to the optional AI router for bounded package-file edits. The issue author must have write, maintain, or admin access. Each successful request opens a review PR; the build workflow runs without signing or repository-write credentials until the PR is merged. A missing router configuration or unsupported upstream should fail with a visible workflow result and can be retried after setup.

## Daily maintenance and deterministic updates

The Cloudflare maintenance heartbeat dispatches `daily-maintenance` once per day at 03:23 UTC. The workflow refreshes AUR snapshots and then checks configured GitHub releases. An exact release asset plus its SHA-256 manifest entry allows a version/checksum-only update. Each changed recipe is built in a separate secretless Arch job; only if every build succeeds does a separate job commit those limited changes to `main` and dispatch the normal build/publish workflow. AUR recipe changes still require a human-reviewed PR. Missing assets, checksum entries, or expected metadata stop the deterministic update and leave the last published package in place.

### Included test package: Flectar Mail

`packages/flectar-mail/` repackages Flectar's official x86_64 `.deb` into an Arch package. The PKGBUILD verifies the upstream SHA-256 and extracts the Debian data archive into the Arch package root; it does not run debtap or execute Debian maintainer scripts. The Debian control dependencies were mapped to Arch packages and the Secret Service/keyring is documented as an optional dependency. Debug-symbol splitting is disabled. The release checker opens a review PR when Flectar publishes a matching release asset and checksum entry.

### Included package: Nimbra Mail

`packages/nimbra-bin/` adapts Nimbra's official release PKGBUILD for this repository's x86_64 catalog. It builds from Nimbra's official Linux tarball, verifies its published SHA-256, and preserves the upstream Arch dependency list and desktop integration. Client machines do not need Nimbra's separate package repository.

## Automatic update checks

- The AUR workflow checks tracked AUR snapshots daily and opens review PRs when recipes change.
- The GitHub release checker looks for newer releases for packages with release metadata in `package.toml`. It updates only the version, release checksum, and `.SRCINFO` when the expected asset and exact checksum-manifest entry exist. It does not source or execute PKGBUILDs.
- Missing assets or checksums stop that package's automatic update for manual review. Upstream release PRs must be reviewed and merged before the package build and publish workflow runs.
- The deterministic checks do not depend on an AI API. AI could later add an optional release-note summary to PRs, but it should not select assets, change checksums, or approve updates.

To maintain a non-AUR package, create `packages/<pkgbase>/package.toml` with:

```toml
pkgbase = "example"
source = "custom"
```

Add a reviewed `PKGBUILD` and matching `.SRCINFO`. Do not generate or refresh `.SRCINFO` in CI: `makepkg --printsrcinfo` reads the PKGBUILD. Keep source checksums or upstream signature verification in the recipe.

## Install from CachyOS / Arch

Import the public repository key from the fixed GitHub Release and locally trust it once:

```bash
curl -fsS https://github.com/OWNER/REPOSITORY/releases/download/repository/repo-key.asc -o /tmp/myrepo-key.asc
sudo pacman-key --add /tmp/myrepo-key.asc
sudo pacman-key --lsign-key FULL_KEY_ID
```

Add this section to `/etc/pacman.conf`, replacing the URL and section name as needed:

```ini
[myrepo]
SigLevel = Required DatabaseOptional
Server = https://github.com/OWNER/REPOSITORY/releases/download/repository
```

Then install and update normally:

```bash
sudo pacman -Syu package-name
sudo pacman -Syu
```

Do not set `TrustAll`. A repository package signature is checked against the locally trusted signing key.

## Failure and retention behavior

Build jobs are independent and use `fail-fast: false`. If one fails, other configured packages still build. The publisher restores the live repository and verifies its existing package and database signatures before applying successful package updates. A failed package's last known-good version stays in the database. Before replacing live Release assets, publishing creates a temporary `recovery-<run-id>` Release with the previous database and any package assets about to be overwritten. It fetches the new database and signature back from GitHub, compares them with the staged files, and verifies the signature before deleting the recovery Release. If publication fails before verification, restore its assets with `gh release download recovery-RUN_ID --repo OWNER/REPOSITORY --dir recovery` followed by `gh release upload repository recovery/* --repo OWNER/REPOSITORY --clobber`. GitHub Release assets update one at a time, so a client refreshing during the short publish window may need to retry. The Pages dashboard deploys separately and contains no package archives.

Build runs compare each recipe hash and latest AUR version with the deployed `status.json`. Use **Actions → Build and publish Arch repository → Run workflow → force** to rebuild all configured packages. Per-package build logs are retained as workflow artifacts for 14 days; failed builds also appear in the Actions run, while failed packages retain their last published version.

The daily check depends on the Cloudflare heartbeat Worker because GitHub scheduled workflows can be delayed or skipped. You can manually run **Daily package maintenance** in Actions at any time. If a verified release update fails its isolated build, the optional router may propose one PKGBUILD repair in a review PR; it must preserve the exact upstream asset URL and checksum, and the normal secretless PR build must pass before merge. If the router is unavailable, the deterministic update remains uncommitted and the workflow reports the failure. If an issue intake failed, reopen the issue to retry; intake is serialized so duplicate package requests cannot race each other.

GitHub Pages has a 1 GB maximum published site size and a soft 100 GB monthly bandwidth limit. Here, Pages carries only the small dashboard; GitHub Release assets carry package downloads. GitHub documents Releases as an alternative when Pages quotas become a concern, but does not promise unlimited bandwidth. [GitHub Pages limits](https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits)

## Prior art considered

- [Chaotic-AUR](https://github.com/chaotic-aur/packages) demonstrates scheduled package builds, source tracking, build state, and review PRs for major PKGBUILD changes. It is a large multi-service build system whose main CI lives on GitLab; its GitHub packages mirror is GPL-3.0. That is more infrastructure than a personal GitHub Actions repo needs. Its old [pkgbuilds v4 list](https://github.com/chaotic-aur/pkgbuilds) was archived in February 2024, so it is not used as a live workflow dependency.
- [pacman-repo-builder](https://github.com/pacman-repo-builder/pacman-repo-builder) already handles dependency ordering and per-package failure policy for collections of PKGBUILDs. It is GPL-3.0 and explicitly expects a Docker container; its documented container flow patches makepkg so it can run as root. The [companion GitHub Action](https://github.com/pacman-repo-builder/action) is MIT licensed. This template uses native makepkg/repo-add commands instead because keeping untrusted PKGBUILDs unprivileged is a core goal, and the initial catalog does not need a large package orchestration layer.
- Arch's documented packaging flow uses makepkg-produced packages and recommends clean build environments; [package signing](https://wiki.archlinux.org/title/Pacman/Package_signing) is how clients verify package origin. This implementation uses a fresh Arch container per package and separates signing from the build job.
- GitHub Pages deploys the small dashboard. GitHub Release assets provide the stable, public file URLs pacman needs for package and database downloads without sending those large files through Pages.

The scaffold scripts and workflows are MIT licensed. Third-party PKGBUILDs, patches, and packaged software retain their own licenses.
