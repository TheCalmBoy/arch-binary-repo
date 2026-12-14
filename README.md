# arch-binary-repo

Signed x86_64 pacman repository, built and published by GitHub Actions.
Packages are release assets; Pages only serves a status page.

## Install

```bash
curl -fL https://github.com/TheCalmBoy/arch-binary-repo/releases/download/repository/repo-key.asc -o /tmp/myrepo-key.asc
sudo pacman-key --add /tmp/myrepo-key.asc
sudo pacman-key --lsign-key A8CB77F6A2823A5A
```

```ini
# /etc/pacman.conf
[myrepo]
SigLevel = Required DatabaseOptional
Server = https://github.com/TheCalmBoy/arch-binary-repo/releases/download/repository
```

```bash
sudo pacman -Syu <package>
```

## Request a package

Open **Issues → Add a package**.

| Source | What to fill in | Name it produces |
| --- | --- | --- |
| AUR | the AUR package name | keeps the AUR name |
| GitHub release | `owner/repo` and the exact asset filename | ends in `-bin` |

The pipeline collects evidence, asks the AI router for a recipe (deterministic
fallback), builds it in a throwaway `archlinux:base-devel` container, opens a
pull request, and merges it automatically when the branch build passes and only
`packages/` changed. Merging to `main` publishes the signed package,
`myrepo.db` and `status.json`.

## What it does

- Imports AUR recipes without executing them.
- Repacks upstream `.deb`, `.rpm`, AppImage, `.tar.*`, or an upstream `.pkg.tar.zst`.
- Derives dependencies from ELF evidence; an unmappable soname is reported, never guessed.
- Records why each recipe looks the way it does in `packages/<pkg>/RATIONALE.md`.
- Repairs known build failures itself (`!lto`, missing `python-setuptools`, an
  undeclared test dependency); an unknown failure is labelled `build-failure`.
- Runs a daily check at 03:23 UTC: a Cloudflare Worker dispatches
  `daily-maintenance`, which refreshes AUR snapshots and verified release updates.

## Naming

`-bin` means the contents were compiled upstream. A source build keeps its real
name. The rule comes from `build_method`, not from the filename.

## Layout

```
packages/<pkg>/                  PKGBUILD, .SRCINFO, package.toml, RATIONALE.md
scripts/                         intake, generator, validators, repairs, analyzers
workers/ai-router/               Cloudflare Worker: recipe repair and review
workers/maintenance-heartbeat/   cron dispatcher
.github/workflows/               intake, build/publish, deploys, tests
```

## Secrets

`REPO_GPG_PRIVATE_KEY` and `REPO_GPG_KEY_ID` sign packages.
`CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` deploy the Workers.
`AI_ROUTER_URL` and `AI_ROUTER_AUTH` drive the router. No credential belongs in
the tree — `keys/` holds the public key only.

Scaffolding is MIT; packaged software keeps its own license.
