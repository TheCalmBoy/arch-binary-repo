set -euo pipefail

pkgbase=${1:?usage: build-package.sh PKGBASE}
[[ "$pkgbase" =~ ^[A-Za-z0-9@._+-]+$ ]] || { echo "invalid pkgbase" >&2; exit 2; }
source_dir="$GITHUB_WORKSPACE/packages/$pkgbase"
output_dir="$GITHUB_WORKSPACE/artifacts/$pkgbase"
[[ -f "$source_dir/PKGBUILD" && -f "$source_dir/.SRCINFO" ]] || { echo "missing reviewed recipe" >&2; exit 2; }

retry() {
  local attempt=1
  until "$@"; do
    if ((attempt >= 3)); then return 1; fi
    sleep "$((attempt * 2))"
    attempt=$((attempt + 1))
  done
}

pacman_cache=()
if [[ -n "${PACMAN_CACHEDIR:-}" ]]; then
  mkdir -p "$PACMAN_CACHEDIR"
  pacman_cache=(--cachedir "$PACMAN_CACHEDIR")
fi
# Cached packages are still signature-checked by pacman, and cached
# sources are still checksum-verified by makepkg.
retry pacman -Syu --noconfirm --needed "${pacman_cache[@]}" base-devel git namcap
useradd --create-home builder 2>/dev/null || true
work=$(mktemp -d "/tmp/build-${pkgbase}.XXXXXX")
trap 'rm -rf "$work"' EXIT
cp -a "$source_dir/." "$work/"
srcdest="${SRCDEST_DIR:-$work/sources}"
mkdir -p "$srcdest"
chown -R builder:builder "$work" "$srcdest"

dependency_list=$(python - "$work/.SRCINFO" <<'PY'
import re, sys
fields = {"depends", "makedepends", "checkdepends"}
valid = re.compile(r"^[A-Za-z0-9@._+-]+$")
seen = set()
for line in open(sys.argv[1], encoding="utf-8"):
    key, sep, value = line.partition("=")
    name = value.strip()
    field = key.strip().split("_", 1)[0]
    arch = key.strip().partition("_")[2]
    if sep and field in fields and arch in {"", "any", "x86_64"}:
        name = re.split(r"[<>=]", name, maxsplit=1)[0].strip()
        if not valid.fullmatch(name):
            raise SystemExit(f"unsafe dependency name in .SRCINFO: {name!r}")
        if name and name not in seen:
            seen.add(name)
            print(name)
PY
)
mapfile -t dependencies <<< "$dependency_list"
if [[ -z "$dependency_list" ]]; then dependencies=(); fi
if ((${#dependencies[@]})); then
  if ! retry pacman -S --noconfirm --needed "${pacman_cache[@]}" "${dependencies[@]}"; then
    for dependency in "${dependencies[@]}"; do
      pacman -S --noconfirm --needed "${pacman_cache[@]}" "$dependency" >/dev/null 2>&1 \
        || echo "::warning::dependency is not available in the configured repositories: $dependency"
    done
  fi
fi

mkdir -p "$output_dir"
chown -R builder:builder "$output_dir"
makepkg_flags=(--cleanbuild --nodeps --noconfirm)
if [[ "${SKIP_CHECK:-0}" == "1" ]]; then
  echo "::warning::running the build without check(): the recipe is missing test dependencies"
  makepkg_flags+=(--nocheck)
fi

build_log="$work/makepkg.log"
: > "$build_log"
attempt_build() {
  if runuser -u builder -- bash -c 'cd "$1" && SRCDEST="$2" makepkg "${@:3}"' _ "$work" "$srcdest" "$@"; then
    return 0
  fi
  if grep -qiE 'failed retrieving|error downloading|could not resolve|connection timed out' "$build_log"; then
    echo "::warning::source download failed; retrying once" >&2
    runuser -u builder -- bash -c 'cd "$1" && SRCDEST="$2" makepkg "${@:3}"' _ "$work" "$srcdest" "$@"
  fi
  return 1
}

# A build that only succeeds after an ephemeral deviation — a deterministic
# repair applied to the throwaway copy, or check() disabled because the
# recipe omits a test dependency — must not publish under the unrepaired
# recipe's hash: status.json would claim the broken recipe built fine and
# the repair would never land. Such a build is verified, the repaired
# recipe is left in the output directory as evidence, and the job then
# fails closed so the repair gets committed (the upstream/AUR automation
# opens that PR itself) instead of recorded as published. A caller that
# commits the repaired recipe itself may set ALLOW_EPHEMERAL_REPAIR=1.
deviation=""
if ! attempt_build "${makepkg_flags[@]}" 2>&1 | tee -a "$build_log"; then
  repair_root="$work/.repair-root"
  mkdir -p "$repair_root/packages/$pkgbase" "$repair_root/scripts"
  cp -a "$source_dir/." "$repair_root/packages/$pkgbase/"
  # Every module repair-build-failure.py imports, directly or transitively:
  # rationale, repairs, and recipe_edits (repairs imports it too). Copying
  # only some of them made this path die on ImportError.
  repair_helpers=(repair-build-failure.py rationale.py repairs.py recipe_edits.py)
  repair_available=1
  for helper in "${repair_helpers[@]}"; do
    if [[ -f "$GITHUB_WORKSPACE/scripts/$helper" ]]; then
      cp "$GITHUB_WORKSPACE/scripts/$helper" "$repair_root/scripts/"
    else
      echo "::warning::deterministic repair unavailable: scripts/$helper is not in this workspace" >&2
      repair_available=0
    fi
  done
  if ((repair_available)) \
      && python "$repair_root/scripts/repair-build-failure.py" "$pkgbase" "$build_log" > "$work/repair.json" 2>&1; then
    echo "::warning::known build failure repaired deterministically, rebuilding: $(cat "$work/repair.json")"
    for recipe_file in PKGBUILD .SRCINFO repairs.toml RATIONALE.md; do
      if [[ -f "$repair_root/packages/$pkgbase/$recipe_file" ]]; then
        cp "$repair_root/packages/$pkgbase/$recipe_file" "$work/$recipe_file"
        # Also leave the repair in the workspace recipe, so a caller that
        # commits workspace changes lands it instead of discarding it.
        cp "$repair_root/packages/$pkgbase/$recipe_file" "$source_dir/$recipe_file" || true
      fi
    done
    mkdir -p "$output_dir/repaired-recipe"
    cp -a "$repair_root/packages/$pkgbase/." "$output_dir/repaired-recipe/"
    cp "$work/repair.json" "$output_dir/repair-applied.json"
    deviation="deterministic repair applied to the recipe copy: $(cat "$work/repair.json")"
    chown -R builder:builder "$work"
    if ! attempt_build --cleanbuild --nodeps --noconfirm 2>&1 | tee -a "$build_log"; then
      echo "::error::the build failed again after the repair" >&2
      exit 1
    fi
  elif [[ "${SKIP_CHECK:-0}" != "1" ]] \
      && grep -q 'A failure occurred in check()' "$build_log" \
      && grep -q 'ModuleNotFoundError' "$build_log"; then
    echo "::warning::check() imports a test dependency the recipe does not declare; rebuilding without it"
    if ! attempt_build --cleanbuild --nodeps --noconfirm --nocheck 2>&1 | tee -a "$build_log"; then
      echo "::error::the build failed again with check() disabled" >&2
      exit 1
    fi
    printf '{"repaired": false, "deviation": "nocheck", "reason": "check() imports an undeclared test dependency"}\n' \
      > "$output_dir/repair-applied.json"
    deviation="built with check() disabled because the recipe omits a test dependency"
  else
    [[ -f "$work/repair.json" ]] && cat "$work/repair.json" >&2
    exit 1
  fi
fi
mapfile -t packages < <(find "$work" -maxdepth 1 -type f -name "$pkgbase-*.pkg.tar.zst" \
  ! -name "$pkgbase-debug-*.pkg.tar.zst" -print)
((${#packages[@]} > 0)) || { echo "makepkg produced no package" >&2; exit 1; }
python "$GITHUB_WORKSPACE/scripts/validate-package.py" "$pkgbase" --check-dependencies "${packages[@]}"
for package in "${packages[@]}"; do cp "$package" "$output_dir/"; done
if [[ -n "$deviation" && "${ALLOW_EPHEMERAL_REPAIR:-0}" != "1" ]]; then
  echo "::error::$pkgbase only built with an uncommitted deviation ($deviation). The repaired recipe is in artifacts/$pkgbase/repaired-recipe/ and repair-applied.json; commit it (automation opens that PR) and rebuild. Refusing to publish under the unrepaired recipe hash." >&2
  exit 3
fi
