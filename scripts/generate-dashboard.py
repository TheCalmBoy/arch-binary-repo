"""Generate a small static package status dashboard.

Writes status.json (schema 2) and a single self-contained index.html
next to the repository directory. No external assets; the only network
use is the pre-existing AUR version lookup for AUR-sourced packages.

Honesty rules:
- update_available is tri-state: true / false / null (unknown).
  Unknown is never rendered as "up to date".
- GitHub-release packages are checked by the daily updater, not here,
  so their upstream state is "unknown" in this snapshot unless the
  package opted out of automatic updates, which is surfaced as
  "stale-risk" with the recorded reason instead of a silent skip.
- An empty/missing repository directory fails closed instead of
  overwriting a good status with an empty one. The one exception is an
  explicit delete-to-empty: --allow-empty (or
  ARCH_REPO_ALLOW_MASS_DELETION=1 / ARCH_REPO_ALLOW_EMPTY_REPO=1, the
  operator tokens the publish pipeline already passes) generates an
  empty status/dashboard for an existing-but-empty repo directory. A
  missing directory still fails closed even then — that is an accident,
  not a deletion.
"""

import html
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_gate  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 2
FINGERPRINT_RE = re.compile(r"\b(?:[0-9A-F]{4}\s+){9}[0-9A-F]{4}\b")

METHOD_LABELS = {
    "upstream-binary": "Upstream binary",
    "aur-recipe": "AUR recipe",
    "aur-binary": "AUR recipe (binary)",
    "aur-source": "AUR recipe (source)",
    "github-source": "GitHub source",
    "custom": "Maintained PKGBUILD",
}

STATE_LABELS = {
    "update-available": "Update available",
    "current": "Up to date",
    "unknown": "Not checked here",
    "stale-risk": "Stale risk: no auto-update",
}


def pkginfo(path):
    raw = subprocess.run(["bsdtar", "-xOf", str(path), ".PKGINFO"], check=True, capture_output=True, text=True).stdout
    values = {}
    for line in raw.splitlines():
        key, sep, value = line.partition(" = ")
        if sep:
            values.setdefault(key, []).append(value)
    return {key: items[0] for key, items in values.items() if items}


def latest_aur_version(pkgbase):
    query = urllib.parse.urlencode({"v": "5", "type": "info", "arg[]": pkgbase})
    try:
        with urllib.request.urlopen(f"https://aur.archlinux.org/rpc/?{query}", timeout=10) as response:
            items = json.load(response).get("results", [])
        return items[0].get("Version", "unknown") if items else "not found"
    except Exception:
        return "unavailable"


def _vercmp_part(a, b):
    """rpmvercmp-style comparison of one version component."""
    i = j = 0
    while i < len(a) or j < len(b):
        while i < len(a) and not a[i].isalnum():
            i += 1
        while j < len(b) and not b[j].isalnum():
            j += 1
        if i >= len(a) or j >= len(b):
            break
        if a[i].isdigit():
            start = i
            while i < len(a) and a[i].isdigit():
                i += 1
            seg_a, num_a = a[start:i].lstrip("0"), True
        else:
            start = i
            while i < len(a) and a[i].isalpha():
                i += 1
            seg_a, num_a = a[start:i], False
        if b[j].isdigit():
            start = j
            while j < len(b) and b[j].isdigit():
                j += 1
            seg_b, num_b = b[start:j].lstrip("0"), True
        else:
            start = j
            while j < len(b) and b[j].isalpha():
                j += 1
            seg_b, num_b = b[start:j], False
        if num_a and not num_b:
            return 1
        if num_b and not num_a:
            return -1
        if num_a:
            if len(seg_a) != len(seg_b):
                return 1 if len(seg_a) > len(seg_b) else -1
        if seg_a != seg_b:
            return 1 if seg_a > seg_b else -1
    if i >= len(a) and j >= len(b):
        return 0
    # A trailing alpha segment is a pre-release (older); trailing
    # numeric/extra content is newer.
    rest = a[i:] if i < len(a) else b[j:]
    sign = 1 if i < len(a) else -1
    first = next((c for c in rest if c.isalnum()), "")
    if first.isalpha():
        return -sign
    return sign


def vercmp(a, b):
    """Compare [epoch:]pkgver[-pkgrel] strings like pacman's vercmp."""
    def split(v):
        epoch, _, rest = v.rpartition(":")
        ver, dash, rel = rest.rpartition("-")
        return (int(epoch) if epoch.isdigit() else 0,
                ver if dash else rest,
                rel if dash else "")
    epoch_a, ver_a, rel_a = split(str(a))
    epoch_b, ver_b, rel_b = split(str(b))
    if epoch_a != epoch_b:
        return 1 if epoch_a > epoch_b else -1
    result = _vercmp_part(ver_a, ver_b)
    if result or not (rel_a and rel_b):
        return result
    return _vercmp_part(rel_a, rel_b)


def repo_fingerprint(root):
    """Fingerprint from keys/README.md, the committed source of truth."""
    try:
        match = FINGERPRINT_RE.search((root / "keys" / "README.md").read_text(encoding="utf-8"))
    except OSError:
        return ""
    return " ".join(match.group(0).split()) if match else ""


def collect_entries(repo_dir, updated_filenames, root, now, aur_lookup=None,
                    allow_empty=False):
    aur_lookup = aur_lookup or latest_aur_version
    status_path = repo_dir.parent / "status.json"
    try:
        previous = json.loads(status_path.read_text(encoding="utf-8")).get("packages", [])
        if not isinstance(previous, list):
            previous = []
    except (OSError, ValueError):
        previous = []
    previous = [item for item in previous if isinstance(item, dict)]

    packages = sorted(repo_dir.glob("*.pkg.tar.zst"))
    if not packages and not allow_empty:
        raise SystemExit(
            f"error: no *.pkg.tar.zst packages in {repo_dir}; "
            "refusing to overwrite status with an empty dashboard "
            "(pass --allow-empty only for an explicit delete-to-empty)"
        )

    entries = []
    for package in packages:
        info = pkginfo(package)
        pkgbase = info.get("pkgbase", "")
        folder = root / "packages" / pkgbase
        source = "custom"
        acquisition = "custom"
        recipe_hash = ""
        descriptor = {}
        descriptor_path = folder / "package.toml"
        if descriptor_path.is_file():
            try:
                descriptor = tomllib.loads(descriptor_path.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError) as error:
                raise SystemExit(f"error: cannot parse {descriptor_path}: {error}") from error
            source = descriptor.get("source", "custom")
            default_acquisition = "aur-recipe" if source == "aur" else "custom"
            acquisition = descriptor.get("acquisition", default_acquisition)
            recipe_hash = build_gate.recipe_digest(folder)

        version = info.get("pkgver", "unknown")
        name = info.get("pkgname", "unknown")
        opt_out = descriptor.get("updater_opt_out") is True
        if source == "aur":
            upstream = aur_lookup(descriptor.get("aur_pkgbase") or pkgbase or name)
            if upstream in {"unknown", "not found", "unavailable"}:
                update_available, state = None, "unknown"
            elif vercmp(upstream, version) > 0:
                update_available, state = True, "update-available"
            else:
                update_available, state = False, "current"
        elif opt_out:
            # Explicitly not auto-updated: never claim it is current.
            upstream, update_available, state = None, None, "stale-risk"
        else:
            # GitHub-release/custom packages are checked by the daily
            # updater; this snapshot does not know, and says so.
            upstream, update_available, state = None, None, "unknown"

        prior = next(
            (item for item in previous if item.get("name") == name and item.get("pkgbase") == pkgbase),
            {},
        )
        last_published = prior.get("last_published", now)
        if package.name in updated_filenames or prior.get("version") != version or prior.get("recipe_hash") != recipe_hash:
            last_published = now

        entry = {
            "name": name,
            "pkgbase": pkgbase,
            "version": version,
            "description": info.get("pkgdesc", ""),
            "latest_upstream": upstream,
            "update_available": update_available,
            "update_state": state,
            "stale_risk": state == "stale-risk",
            "arch": info.get("arch", "unknown"),
            "method": METHOD_LABELS.get(acquisition, str(acquisition)),
            "last_published": last_published,
            "recipe_hash": recipe_hash,
            "size_bytes": package.stat().st_size,
            "install_command": f"sudo pacman -S myrepo/{name}",
        }
        if descriptor.get("github_repo"):
            entry["github_repo"] = descriptor["github_repo"]
        if opt_out:
            entry["updater_opt_out_reason"] = str(descriptor.get("updater_opt_out_reason", ""))
        entries.append(entry)
    return entries


def render_html(entries, generated_at, fingerprint):
    esc = lambda value: html.escape(str(value), quote=True)  # noqa: E731
    rows = []
    for item in entries:
        state = item["update_state"]
        badge = f'<span class="badge badge-{esc(state)}">{esc(STATE_LABELS.get(state, state))}</span>'
        upstream = item["latest_upstream"] if item["latest_upstream"] else "—"
        title = esc(item.get("updater_opt_out_reason", ""))
        rows.append(
            "<tr>"
            f"<td><strong>{esc(item['name'])}</strong>"
            + (f"<br><span class=\"desc\">{esc(item['description'])}</span>" if item["description"] else "")
            + f"<br><code>{esc(item['install_command'])}</code></td>"
            f"<td>{esc(item['version'])}</td>"
            f"<td>{esc(upstream)}</td>"
            f"<td title=\"{title}\">{badge}</td>"
            f"<td>{esc(item['arch'])}</td>"
            f"<td>{esc(item['method'])}</td>"
            f"<td><time datetime=\"{esc(item['last_published'])}\">{esc(item['last_published'])}</time></td>"
            "</tr>"
        )
    fingerprint_block = ""
    if fingerprint:
        compact = fingerprint.replace(" ", "")
        fingerprint_block = f"""
<h2>Install</h2>
<p>Verify the signing key fingerprint before trusting it:</p>
<pre>{esc(fingerprint)}</pre>
<pre>curl -fL https://github.com/TheCalmBoy/arch-binary-repo/releases/download/repository/repo-key.asc -o /tmp/myrepo-key.asc
gpg --show-keys --with-fingerprint /tmp/myrepo-key.asc
# Stop unless the fingerprint printed is exactly the one above.
sudo pacman-key --add /tmp/myrepo-key.asc
sudo pacman-key --lsign-key {esc(compact)}</pre>
<pre>[myrepo]
SigLevel = Required DatabaseRequired
Server = https://github.com/TheCalmBoy/arch-binary-repo/releases/download/repository</pre>
<p>Then <code>sudo pacman -Sy</code> and install with the per-package
command in the table. Verify with <code>pacman -Sl myrepo</code>.</p>"""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Personal Arch Repository</title>
<style>
:root {{ color-scheme: light dark; --bg:#fff; --fg:#202936; --muted:#5b6572; --border:#ccd3dc; --code:#eef1f5; --warn:#8a5a00; --warn-bg:#fff3d6; --ok:#116329; --ok-bg:#dafbe1; --bad:#9e2a2b; --bad-bg:#ffe1e0; --unk:#444c56; --unk-bg:#eaeef2; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#0d1117; --fg:#e6edf3; --muted:#9aa7b4; --border:#30363d; --code:#161b22; --warn:#e3b341; --warn-bg:#3a2d04; --ok:#3fb950; --ok-bg:#0f2d1a; --bad:#ff7b72; --bad-bg:#3d1414; --unk:#9aa7b4; --unk-bg:#21262d; }}
}}
body {{ font:16px system-ui,sans-serif; max-width:75rem; margin:2rem auto; padding:0 1rem; background:var(--bg); color:var(--fg); }}
.table-wrap {{ overflow-x:auto; }}
table {{ border-collapse:collapse; width:100%; }}
th,td {{ text-align:left; padding:.6rem; border-bottom:1px solid var(--border); vertical-align:top; }}
code,pre {{ background:var(--code); border-radius:.3rem; }}
code {{ padding:.12rem .3rem; font-size:.85em; }}
pre {{ padding:.8rem; overflow-x:auto; }}
.desc,.muted {{ color:var(--muted); font-size:.9em; }}
.badge {{ border-radius:1rem; padding:.15rem .6rem; font-size:.85em; white-space:nowrap; }}
.badge-current {{ color:var(--ok); background:var(--ok-bg); }}
.badge-update-available {{ color:var(--warn); background:var(--warn-bg); }}
.badge-stale-risk {{ color:var(--bad); background:var(--bad-bg); }}
.badge-unknown {{ color:var(--unk); background:var(--unk-bg); }}
#stale-banner {{ display:none; border:1px solid var(--warn); background:var(--warn-bg); color:var(--fg); padding:.8rem; border-radius:.4rem; }}
input[type=search] {{ padding:.5rem; width:min(24rem,100%); margin:.5rem 0 1rem; }}
</style>
</head>
<body>
<h1>Personal Arch Repository</h1>
<p>{len(entries)} packages. Generated <time id="generated-at" datetime="{esc(generated_at)}">{esc(generated_at)}</time>
<span id="generated-ago" class="muted"></span>.
Machine-readable status: <a href="status.json">status.json</a> ·
Signing key: <a href="repo-key.asc">repo-key.asc</a></p>
<p id="stale-banner" role="alert">This status is more than 48 hours old.
The publish pipeline may be stalled; treat versions and update states as stale.</p>
<label>Filter packages <input type="search" id="filter" placeholder="name, description, state…"></label>
<div class="table-wrap">
<table>
<caption class="muted">Published packages, repository versions, and update state.
“Not checked here” means the daily updater owns the check; it does not mean up to date.</caption>
<thead><tr>
<th scope="col">Package</th><th scope="col">Repository version</th>
<th scope="col">Latest upstream</th><th scope="col">Update state</th>
<th scope="col">Architecture</th><th scope="col">Source</th>
<th scope="col">Last published (UTC)</th>
</tr></thead>
<tbody>
{chr(10).join(rows)}
</tbody>
</table>
</div>
{fingerprint_block}
<script>
(function () {{
  var generated = Date.parse(document.getElementById("generated-at").getAttribute("datetime"));
  if (!isNaN(generated)) {{
    var hours = Math.floor((Date.now() - generated) / 3600000);
    document.getElementById("generated-ago").textContent =
      hours < 1 ? "(under an hour ago)" : "(" + hours + "h ago)";
    if (hours > 48) document.getElementById("stale-banner").style.display = "block";
  }}
  var filter = document.getElementById("filter");
  filter.addEventListener("input", function () {{
    var needle = filter.value.toLowerCase();
    document.querySelectorAll("tbody tr").forEach(function (row) {{
      row.style.display = row.textContent.toLowerCase().includes(needle) ? "" : "none";
    }});
  }});
}})();
</script>
</body>
</html>
"""


def main(argv=None, root=ROOT, env=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    allow_empty = "--allow-empty" in argv
    argv = [arg for arg in argv if arg != "--allow-empty"]
    allow_empty = allow_empty or env.get("ARCH_REPO_ALLOW_MASS_DELETION") == "1" \
        or env.get("ARCH_REPO_ALLOW_EMPTY_REPO") == "1"
    if len(argv) < 1:
        raise SystemExit(
            "usage: generate-dashboard.py [--allow-empty] REPO_DIR [UPDATED_FILES...]")
    repo_dir = Path(argv[0])
    if not repo_dir.is_dir():
        # Even an explicit delete-to-empty keeps the (now empty) repo
        # directory; a missing one is an accident and fails closed.
        raise SystemExit(f"error: repository directory {repo_dir} does not exist; refusing to overwrite status")
    updated_filenames = {Path(path).name for path in argv[1:]}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    entries = collect_entries(repo_dir, updated_filenames, root, now,
                              allow_empty=allow_empty)

    status = {
        "schema": SCHEMA,
        "generated_at": now,
        "package_count": len(entries),
        "packages": entries,
    }
    commit = env.get("GITHUB_SHA") or env.get("STATUS_COMMIT")
    if commit:
        status["commit"] = commit
    server = env.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    if env.get("GITHUB_REPOSITORY") and env.get("GITHUB_RUN_ID"):
        status["run_url"] = f"{server}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"

    status_path = repo_dir.parent / "status.json"
    index_path = repo_dir.parent / "index.html"
    status_tmp = status_path.with_suffix(".json.tmp")
    index_tmp = index_path.with_suffix(".html.tmp")
    status_tmp.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    index_tmp.write_text(render_html(entries, now, repo_fingerprint(root)), encoding="utf-8")
    status_tmp.replace(status_path)
    index_tmp.replace(index_path)


if __name__ == "__main__":
    main()
