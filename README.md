# arch-binary-repo

Signed x86_64 pacman repository, built and published by GitHub Actions.
Packages are release assets. The status dashboard is at
<https://thecalmboy.github.io/arch-binary-repo/> (machine-readable:
[status.json](https://thecalmboy.github.io/arch-binary-repo/status.json);
Pages also serves the public signing key, `repo-key.asc`). The dashboard
shows when it was generated and each package's update state — including
"stale risk" for packages that are explicitly not auto-updated, which is
never shown as "up to date".

The pipeline is autonomous and deterministic first: verified evidence,
mechanical version/checksum updates, a known-failure repair catalogue, and
hard validation gates decide what publishes. An LLM is only a fallback for
ambiguous evidence or unknown build failures, it receives the full evidence
bundle (diff, build log, validation output, catalog state), and its patch is
re-validated deterministically before use. There is no human review step.

## Install

Download the public key, then verify its fingerprint before trusting it.
The release asset is mutable, so the fingerprint below — also committed in
[`keys/repo-key.asc`](keys/repo-key.asc) — is the source of truth:

```
394F 275E 3772 D671 2500  9847 A8CB 77F6 A282 3A5A
```

```bash
curl -fL https://github.com/TheCalmBoy/arch-binary-repo/releases/download/repository/repo-key.asc -o /tmp/myrepo-key.asc
gpg --show-keys --with-fingerprint /tmp/myrepo-key.asc
# Stop unless the fingerprint printed is exactly the one above.
sudo pacman-key --add /tmp/myrepo-key.asc
sudo pacman-key --lsign-key 394F275E3772D67125009847A8CB77F6A2823A5A
```

Add the repository to `/etc/pacman.conf`:

```ini
[myrepo]
SigLevel = Required DatabaseRequired
Server = https://github.com/TheCalmBoy/arch-binary-repo/releases/download/repository
```

> **Placement matters.** pacman prefers the first repository that contains a
> package name, regardless of version. Put `[myrepo]` **above** `[core]` and
> `[extra]` if you want this repository's builds of same-named packages
> (for example `rasdaemon` or the `python-*` packages) to shadow the
> official ones — that means trusting this repository over Arch for those
> names. Put it **below** them and the official packages win; same-named
> packages here will then never install.

```bash
sudo pacman -Syu <package>
```

Verify the repository is configured and see what it offers:

```bash
pacman -Sl myrepo          # list every package in this repository
pacman -Si myrepo/<package>  # details for one package
```

## Packages

32 packages at the time of writing; the
[dashboard](https://thecalmboy.github.io/arch-binary-repo/) and
`pacman -Sl myrepo` are the live list, this table can lag a publish.

| Package | Version | What it is |
|---|---|---|
| aether-bin | 2.5.0-1 | Upstream Aether binary repackaged |
| euphonica | 0.99.8-3 | MPD client (Rust, GTK, Libadwaita) |
| ferricone-bin | 1.4.0-1 | Media player on libVLC 4 |
| flectar-mail-bin | 0.1.0.beta.1-1 | Native Slint mail client |
| graftcp | 0.12.0-1 | Redirects TCP/UDP/DNS to SOCKS5 or HTTP proxies |
| hiddify-desktop-bin | 5.9.15-2 | Multi-platform auto-proxy client (Sing-box, X-ray, …) |
| muselink-bin | 0.7.3-1 | Connect Muse to your PC |
| nimbra-bin | 0.1.60-1 | Email client |
| nyams-bin | 0.3.10-1 | Media stack manager with Podman support |
| omniroute-rust | 1.2.3-30 | OpenAI-compatible multi-provider AI gateway |
| omniroute-rust-gui | 1.2.3-30 | OmniRoute desktop shell |
| pacz-bin | 0.3.1-1 | pacman wrapper with parallel downloads |
| pulse-download-manager-bin | 1.0.68-2 | Download manager — **stale risk**: upstream ships no checksum asset, so it is not auto-updated (upstream was at 1.0.80 on 2026-12-26) |
| python-camoucat | 0.5.12-1 | Camoucat anti-detect Firefox launcher (formerly Camoufox); custom PyPI recipe, manual bumps (stale risk) |
| python-camoucore | 0.8.3-1 | Shared Camoucat/Camouwolf launcher core, exact pin of python-camoucat; custom PyPI recipe, manual bumps (stale risk); launch broken vs Arch playwright 1.66, upstream requires <1.63 |
| python-camoufox | 0.5.11-3 | Deprecation shim over python-camoucat; installs/imports again now that the chain is packaged here, but browser launch is broken against Arch python-playwright 1.66 (camoucore requires <1.63) |
| python-cursory | 2.1.0-1 | Cursor trajectory generation (python-myuri dependency); custom PyPI recipe, manual bumps (stale risk) |
| python-fastuuid | 0.14.0-3 | Python bindings to Rust's UUID library |
| python-fpgen | 1.3.0-1 | Browser fingerprint generation (python-camoucore dependency); custom PyPI recipe, manual bumps (stale risk) |
| python-inquirer | 3.4.1-1 | Interactive CLI prompts (python-camoucore dependency); custom PyPI recipe, manual bumps (stale risk) |
| python-language-tags | 1.3.2-1 | BCP 47 language tags (python-camoucore dependency); custom PyPI recipe, manual bumps (stale risk) |
| python-myuri | 5.1.1-1 | Human-like cursor movement (python-camoucore dependency, exact pin); custom PyPI recipe, manual bumps (stale risk) |
| python-playwright-captcha | 0.1.6-1 | Captcha solving for Playwright-based frameworks |
| python-readchar | 4.2.2-1 | Read key strokes (python-inquirer dependency), from AUR |
| python-screeninfo | 0.8.1-1 | Physical screen size/location (python-camoucore dependency); custom PyPI recipe, manual bumps (stale risk) |
| python-ua-parser | 1.0.2-1 | User agent parser (python-camoucore dependency); custom PyPI recipe, manual bumps (stale risk) |
| python-ua-parser-builtins | 202610-1 | Precompiled uap-core dataset for python-ua-parser; custom PyPI recipe, manual bumps (stale risk) |
| python-uuid7 | 0.1.0-1 | UUID version 7 |
| rasdaemon | 1.0.1-1 | RAS logging tool |
| squirreldisk-bin | 2.7.0-1 | Upstream SquirrelDisk binary repackaged — stale risk: no upstream checksum asset, not auto-updated |
| ungoogled-chromium-bin | 159.0.8154.58-1 | Ungoogled Chromium — stale risk: upstream tag format not yet supported by the updater, not auto-updated |
| ungoogled-chromium-portable-bin | 159.0.8154.58-2 | Ungoogled Chromium portable — **stale risk**: not auto-updated (upstream was at 159.0.8154.112 on 2026-12-26) |

"Stale risk" GitHub-release packages carry an explicit `updater_opt_out`
with the reason in their `package.toml`. Custom PyPI recipes (the
camoucat chain) have no updater mechanism yet at all: `scripts/doctor.py`
surfaces them as stale-risk warnings and their bumps are manual, while
the dashboard shows them as not checked. Neither is silently skipped.

## Removal / rollback

Remove the `[myrepo]` stanza from `/etc/pacman.conf`, then reinstall any
packages it shadowed from the official repositories and refresh:

```bash
sudo pacman -Syu <shadowed-package>   # e.g. rasdaemon, python-* packages
sudo pacman -Sy
```

Optionally drop the signing key:
`sudo pacman-key --delete 394F275E3772D67125009847A8CB77F6A2823A5A`.
Packages installed only from this repository keep working until removed
with `pacman -Rns <package>`; they simply stop receiving updates. To roll
back one package, install a retained older release asset directly with
`sudo pacman -U <url-or-file>` (the repository keeps the current version
plus one previous for most packages).

## Troubleshooting

- **"unknown trust" / signature errors** — the key is not locally signed.
  Redo the `pacman-key --add` + `--lsign-key` steps above and check the
  fingerprint matches exactly; do not lower `SigLevel` to work around it.
- **Database 404 or partial sync (`failed retrieving file 'myrepo.db'`)** —
  the `Server` URL must be exactly the release download URL above with no
  trailing path added; pacman appends `myrepo.db` itself. Re-run
  `sudo pacman -Syy` after fixing it.
- **Package installs from Arch instead of here (or never updates)** —
  repository placement: pacman takes the first repository containing the
  name. Move `[myrepo]` above `[core]`/`[extra]` to shadow official
  packages, below them to prefer official ones. Check the winner with
  `pacman -Si <package>` (the `Repository` field).

## Request a package

Only repository collaborators with write access can start this
automation — the workflow checks the issue author's permission first,
and a request from anyone else gets no automation and no reply. If that
is you: open **Issues → Add a package** and give just the package name. The
pipeline resolves the source itself (AUR recipe or GitHub release; a
`-bin` suffix is added only for upstream-binary repacks) and comments on
the issue at every step: started with the resolved source, candidate pull
request, published, or failed with the reason and how to retry. The
optional form fields are hints that override the automatic choice. A bare
name as an issue title/body also works once a collaborator adds the
`add-package` label. The issue closes automatically once the package is
verified in the live published repository.

The pipeline collects evidence and generates the recipe deterministically;
the AI router is consulted only when the evidence is ambiguous. It builds in
a throwaway `archlinux:base-devel` container, opens a pull request, and
merges it automatically when the branch build passes for the exact merged
commit and only `packages/` changed. Merging to `main` publishes the signed
package, `myrepo.db` and `status.json`.

## What it does

- Imports AUR recipes without executing them. The snapshot fingerprint
  covers the whole PKGBUILD, so upstream recipe fixes sync even without a
  pkgrel bump; recorded deterministic repairs are re-applied on refresh.
- Updates GitHub-release packages deterministically: every occurrence of the
  old version moves, quoted `pkgver` is read correctly, `pkgrel` resets on a
  new version, is preserved when already current, and increments when the
  same version is re-cut with different bytes.
- Repacks upstream `.deb`, `.rpm`, AppImage, `.tar.*`, or an upstream `.pkg.tar.zst`.
- Derives dependencies from ELF evidence; an unmappable soname is reported, never guessed.
- Records why a recipe looks the way it does in `packages/<pkg>/RATIONALE.md`
  where one exists — currently 6 of 32 packages have one; the rest have
  none yet (`scripts/doctor.py` lists them as warnings).
- Repairs known build failures itself (`!lto`, missing `python-setuptools`).
  A build that only succeeds after a repair — or with `check()` disabled —
  is verified but not published under the unrepaired recipe's hash; the
  repaired recipe is committed by automation and rebuilt. Unknown failures
  go to the LLM fallback with the full evidence bundle, then to a
  `build-failure` label.
- Runs a daily check at 03:23 UTC: a Cloudflare Worker dispatches
  `daily-maintenance`, which refreshes AUR snapshots and verified release
  updates. Reusable workflows receive only the secrets they need
  (`AI_ROUTER_AUTH`), never inherited wholesale, and every GitHub Action is
  pinned by commit SHA.

## Naming

The `-bin` suffix is only for upstream-binary repacks; a source build keeps
its real name without `-bin`. The rule comes from `build_method`, not from
the filename.

## Layout

```
packages/<pkg>/                  PKGBUILD, .SRCINFO, package.toml (RATIONALE.md for 6 of 32)
scripts/                         intake, generator, validators, repairs, analyzers
scripts/doctor.py                one-command local catalog validation (--json for machines)
workers/ai-router/               Cloudflare Worker: LLM fallback repair/review
workers/maintenance-heartbeat/   cron dispatcher
keys/                            public signing key + fingerprint
.github/workflows/               intake, build/publish, deploys, tests
```

## Secrets

No credential belongs in the tree or in a plain-text Worker variable.

- GitHub Actions secrets: `REPO_GPG_PRIVATE_KEY` signs packages (the public
  half is committed in `keys/`); `CLOUDFLARE_API_TOKEN` and
  `CLOUDFLARE_ACCOUNT_ID` deploy the Workers; `AI_ROUTER_AUTH` is the
  router bearer token. `REPO_GPG_KEY_ID` and `AI_ROUTER_URL` are
  non-secret repository variables.
- Cloudflare Worker secrets (`wrangler secret put`, never `[vars]`):
  `AI_ROUTER_AUTH`, every `CF_API_TOKEN_<n>`, and the heartbeat's
  `GITHUB_DISPATCH_TOKEN`. Account IDs (`CF_ACCOUNT_ID_<n>`) and caps are
  not credentials and may stay variables. Tokens that previously lived as
  plain-text variables must be rotated, since variable values are visible
  in the dashboard and retained in version history.

Scaffolding is MIT; packaged software keeps its own license.
