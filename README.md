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
4. Confirm the repository's default branch is named `main`, or update the workflow branch filters to match it. Under **Settings → Actions → General → Workflow permissions**, select **Read and write permissions** and enable **Allow GitHub Actions to create and approve pull requests**. Package build jobs get read-only access; the publishing job gets write access to update the fixed Release, and trusted intake/update jobs request write access to open review PRs.
5. Add a reviewed package, then merge it to `main`. The first successful workflow publishes the package repository.
6. Configure the repository Actions secrets `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` for Worker deployment. The path-scoped deploy workflows automatically redeploy the AI router or maintenance heartbeat after changes to that Worker reach `main`; each can also be started manually. Configure `AI_ROUTER_URL` as a repository variable and `AI_ROUTER_AUTH` as an Actions secret before enabling AI package review or GitHub release package intake. See the [AI router](workers/ai-router/README.md) and [maintenance heartbeat](workers/maintenance-heartbeat/README.md) setup guides.

For example, create an unattended dedicated key locally and upload the private export directly to GitHub Secrets with the GitHub CLI (the key is never written to this repository):

```bash
gpg --batch --pinentry-mode loopback --passphrase '' \
  --quick-generate-key 'Personal Arch Repository' ed25519 sign 0
gpg --list-secret-keys --keyid-format long
gpg --armor --export-secret-keys FULL_KEY_ID | gh secret set REPO_GPG_PRIVATE_KEY
gh variable set REPO_GPG_KEY_ID --body FULL_KEY_ID
```

The private key has no passphrase because repository signing runs unattended. Treat the Actions secret as a production signing credential: restrict repository administration, keep the workflow off untrusted pull request events, and rotate the key if it is exposed. The private key is imported only in the publisher job after package builds finish. Package signing remains required for pacman clients.

## Request a package without cloning

Once the `package-intake.yml` workflow is merged to `main` and GitHub Actions is allowed to create pull requests, open **Issues → Add a package**. Pick any package base that ends in `-bin`.

- For an AUR package, enter its exact `-bin` package base. The workflow imports its recipe without running it, then asks the optional AI router to review the PKGBUILD and existing packaging support files for evidence-based security and packaging issues. Its findings and any validated small fixes appear in the PR. If AI is unavailable, the PR says the review was deferred.
- For an upstream GitHub release, enter `owner/repository` and the exact release asset filename. This path uses the optional Cloudflare AI router to prepare a candidate recipe.

The issue author must have write, maintain, or admin access. The workflow opens a review PR; it builds without signing credentials and publishes only after you merge that PR. You do not need to clone the repository or edit files locally to request a package.

## Maintainer-only local AUR import

Maintainers can also import an AUR snapshot from a local clone:

```bash
python3 scripts/add-aur-package.py package-name-bin
```

The helper downloads the AUR snapshot but does not execute it. Review `PKGBUILD`, `.SRCINFO`, patches, install scripts, and source URLs/checksums. Then commit the new `packages/<pkgbase>/` directory. The daily update workflow creates a review PR when the tracked AUR recipe changes; merge after reviewing the diff. Recipe PRs do not get signing secrets and are not built before merge.

Every catalog package base and published package name must end in `-bin`. In this repository, `-bin` is a package naming convention for the binary package users install; it does not mean CI must reuse a precompiled upstream binary. A recipe may package an upstream binary or compile upstream source. The `acquisition` field records where the recipe/source comes from (for example, an AUR recipe or an upstream binary); it does not classify whether the PKGBUILD compiles source.

AI review is limited to the recipe and the package's existing support files. It does not inspect or certify the security of the application's source code. Treat findings as review suggestions: maintainers decide what to keep, and new or structural package changes still require a human-reviewed PR and the normal secretless build checks.

## Daily maintenance and deterministic updates

The Cloudflare maintenance heartbeat dispatches `daily-maintenance` once per day at 03:23 UTC. The workflow refreshes AUR snapshots and then checks configured GitHub releases. An exact release asset plus its SHA-256 manifest entry allows a version/checksum-only update. Each changed recipe is built in a separate secretless Arch job; only if every build succeeds does a separate job commit those limited changes to `main` and dispatch the normal build/publish workflow. AUR recipe changes still require a human-reviewed PR. Missing assets, checksum entries, or expected metadata stop the deterministic update and leave the last published package in place.

### Included package: Flectar Mail

`packages/flectar-mail-bin/` repackages Flectar's official x86_64 `.deb` into an Arch package. Its Arch package name ends in `-bin`; the recipe verifies the upstream SHA-256 and extracts the Debian data archive without running debtap or Debian maintainer scripts. It replaces the prior `flectar-mail` package name during upgrade. The Debian control dependencies were mapped to Arch packages and the Secret Service/keyring is documented as an optional dependency. Debug-symbol splitting is disabled.

### Included package: Nimbra Mail

`packages/nimbra-bin/` adapts Nimbra's official release PKGBUILD for this repository's x86_64 catalog. It builds from Nimbra's official Linux tarball, verifies its published SHA-256, and preserves the upstream Arch dependency list and desktop integration. Client machines do not need Nimbra's separate package repository.

## Automatic update checks

- The AUR workflow checks tracked AUR snapshots daily and opens review PRs when recipes change. It asks the AI router to review changed recipe files and includes its findings in the PR; router outages are reported as deferred review and do not block deterministic snapshot collection.
- The GitHub release checker looks for newer releases for packages with release metadata in `package.toml`. It updates only the version, release checksum, and `.SRCINFO` when the expected asset and exact checksum-manifest entry exist. It does not source or execute PKGBUILDs.
- Missing assets or checksums stop that package's automatic update for manual review. Upstream release PRs must be reviewed and merged before the package build and publish workflow runs.
- The deterministic checks do not depend on an AI API. AI could later add an optional release-note summary to PRs, but it should not select assets, change checksums, or approve updates.

To maintain a non-AUR package, create `packages/<pkgbase>/package.toml` with a `-bin` package base, for example:

```toml
pkgbase = "example-bin"
source = "custom"
```

Add a reviewed `PKGBUILD` and matching `.SRCINFO`. Do not generate or refresh `.SRCINFO` in CI: `makepkg --printsrcinfo` reads the PKGBUILD. Keep source checksums or upstream signature verification in the recipe.

## Install from CachyOS / Arch

Import the public repository key from the fixed GitHub Release and locally trust it once:

```bash
curl -fL https://github.com/TheCalmBoy/arch-binary-repo/releases/download/repository/repo-key.asc -o /tmp/myrepo-key.asc
sudo pacman-key --add /tmp/myrepo-key.asc
sudo pacman-key --lsign-key A8CB77F6A2823A5A
```

Add this section to `/etc/pacman.conf`, replacing the URL and section name as needed:

```ini
[myrepo]
SigLevel = Required DatabaseOptional
Server = https://github.com/TheCalmBoy/arch-binary-repo/releases/download/repository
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
