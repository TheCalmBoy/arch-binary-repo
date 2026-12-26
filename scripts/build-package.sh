#!/usr/bin/env bash
set -euo pipefail

pkgbase=${1:?usage: build-package.sh PKGBASE}
[[ "$pkgbase" =~ ^[a-z0-9][a-z0-9@._+-]*$ ]] || { echo "invalid pkgbase" >&2; exit 2; }
[[ -n "${GITHUB_WORKSPACE:-}" ]] || { echo "GITHUB_WORKSPACE is not set" >&2; exit 2; }
source_dir="$GITHUB_WORKSPACE/packages/$pkgbase"
output_dir="$GITHUB_WORKSPACE/artifacts/$pkgbase"
# Root copies recipe files back and forth below; a symlinked recipe path
# would let the builder redirect those writes outside the package.
[[ ! -L "$source_dir" && ! -L "$source_dir/PKGBUILD" && ! -L "$source_dir/.SRCINFO" ]] \
  || { echo "refusing symlinked recipe path" >&2; exit 2; }
[[ -f "$source_dir/PKGBUILD" && -f "$source_dir/.SRCINFO" ]] || { echo "missing reviewed recipe" >&2; exit 2; }
if find "$source_dir" -type l -print -quit | grep -q .; then
  echo "refusing symlink inside recipe directory" >&2; exit 2
fi
[[ ! -L "$GITHUB_WORKSPACE/artifacts" && ! -L "$output_dir" ]] \
  || { echo "refusing symlinked output path" >&2; exit 2; }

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
# Evidence/log files live in a root-only directory the builder cannot
# reach, so a planted symlink cannot redirect root's tee/cp writes.
evidence_dir=$(mktemp -d "/tmp/build-evidence-${pkgbase}.XXXXXX")
trap 'rm -rf "$work" "$evidence_dir"' EXIT
cp -a "$source_dir/." "$work/"
srcdest="${SRCDEST_DIR:-$work/sources}"
mkdir -p "$srcdest"
chown -R builder:builder "$work" "$srcdest"

dependency_list=$(python3 - "$work/.SRCINFO" <<'PY'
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

# Clean output: stale packages/evidence from a previous run must never be
# collected or uploaded as this build's result.
rm -rf "$output_dir"
mkdir -p "$output_dir"
chown -R builder:builder "$output_dir"
makepkg_flags=(--cleanbuild --nodeps --noconfirm)
if [[ "${SKIP_CHECK:-0}" == "1" ]]; then
  echo "::warning::running the build without check(): the recipe is missing test dependencies"
  makepkg_flags+=(--nocheck)
fi

build_log="$evidence_dir/makepkg.log"
: > "$build_log"
attempt_build() {
  # Drop stale outputs from a previous attempt so collection can only
  # ever see this attempt's packages.  rm on a planted symlink unlinks
  # the link itself, never its target.
  rm -f "$work"/*.pkg.tar.zst
  local offset status
  offset=$(stat -c %s "$build_log")
  runuser -u builder -- bash -c 'cd "$1" && SRCDEST="$2" makepkg "${@:3}"' _ "$work" "$srcdest" "$@" 2>&1 | tee -a "$build_log"
  status=${PIPESTATUS[0]}
  if ((status == 0)); then
    return 0
  fi
  # Only this attempt's log slice decides the download retry, and the
  # retry's own status is the result (a successful retry used to still
  # return 1 and divert a good build into the repair path).
  if tail -c "+$((offset + 1))" "$build_log" | grep -qiE 'failed retrieving|error downloading|could not resolve|connection timed out'; then
    echo "::warning::source download failed; retrying once" >&2
    rm -f "$work"/*.pkg.tar.zst
    runuser -u builder -- bash -c 'cd "$1" && SRCDEST="$2" makepkg "${@:3}"' _ "$work" "$srcdest" "$@" 2>&1 | tee -a "$build_log"
    return "${PIPESTATUS[0]}"
  fi
  return "$status"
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
if ! attempt_build "${makepkg_flags[@]}"; then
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
      && python3 "$repair_root/scripts/repair-build-failure.py" "$pkgbase" "$build_log" > "$evidence_dir/repair.json" 2>&1; then
    repair_summary=$(tr '\n' ' ' < "$evidence_dir/repair.json" | cut -c1-500)
    echo "::warning::known build failure repaired deterministically, rebuilding: $repair_summary"
    for recipe_file in PKGBUILD .SRCINFO repairs.toml RATIONALE.md; do
      repaired_file="$repair_root/packages/$pkgbase/$recipe_file"
      [[ -f "$repaired_file" && ! -L "$repaired_file" ]] || continue
      # Never copy through a symlink the builder planted in the work or
      # workspace recipe paths.
      [[ ! -L "$work/$recipe_file" && ! -L "$source_dir/$recipe_file" ]] \
        || { echo "::error::refusing symlinked recipe file: $recipe_file" >&2; exit 2; }
      cp "$repaired_file" "$work/$recipe_file"
      # Also leave the repair in the workspace recipe, so a caller that
      # commits workspace changes lands it instead of discarding it.
      cp "$repaired_file" "$source_dir/$recipe_file" || true
    done
    rm -rf "$output_dir/repaired-recipe" "$output_dir/repair-applied.json"
    mkdir -p "$output_dir/repaired-recipe"
    cp -a "$repair_root/packages/$pkgbase/." "$output_dir/repaired-recipe/"
    cp "$evidence_dir/repair.json" "$output_dir/repair-applied.json"
    deviation="deterministic repair applied to the recipe copy: $repair_summary"
    chown -R builder:builder "$work"
    if ! attempt_build "${makepkg_flags[@]}"; then
      echo "::error::the build failed again after the repair" >&2
      exit 1
    fi
  elif [[ "${SKIP_CHECK:-0}" != "1" ]] \
      && grep -q 'A failure occurred in check()' "$build_log" \
      && grep -q 'ModuleNotFoundError' "$build_log"; then
    echo "::warning::check() imports a test dependency the recipe does not declare; rebuilding without it"
    if ! attempt_build "${makepkg_flags[@]}" --nocheck; then
      echo "::error::the build failed again with check() disabled" >&2
      exit 1
    fi
    rm -f "$output_dir/repair-applied.json"
    printf '{"repaired": false, "deviation": "nocheck", "reason": "check() imports an undeclared test dependency"}\n' \
      > "$output_dir/repair-applied.json"
    deviation="built with check() disabled because the recipe omits a test dependency"
  else
    [[ -f "$evidence_dir/repair.json" ]] && cat "$evidence_dir/repair.json" >&2
    exit 1
  fi
fi
# Collect by the pkgnames .SRCINFO declares (split packages are not all
# prefixed by the pkgbase), excluding each pkgname's -debug split.  A
# pkgname that itself ends in -debug is a real package and stays.
mapfile -t pkgnames < <(sed -n 's/^pkgname = //p' "$source_dir/.SRCINFO" | sort -u)
((${#pkgnames[@]} > 0)) || { echo "no pkgname in .SRCINFO" >&2; exit 1; }
packages=()
for pkgname in "${pkgnames[@]}"; do
  [[ "$pkgname" =~ ^[a-z0-9][a-z0-9@._+-]*$ ]] || { echo "invalid pkgname in .SRCINFO: $pkgname" >&2; exit 2; }
  while IFS= read -r -d '' package; do
    # Filename is pkgname-pkgver-pkgrel-arch.pkg.tar.zst and neither
    # pkgver nor pkgrel contains a hyphen, so the remainder after the
    # pkgname must have exactly three hyphen-separated parts.  That keeps
    # split packages (foo-tools) and their debug splits (foo-tools-debug)
    # out of foo's matches, which a plain prefix glob cannot.
    remainder=${package##*/}
    remainder=${remainder#"$pkgname"-}
    if [[ "$remainder" =~ ^[^-]+-[^-]+-[^-]+\.pkg\.tar\.zst$ ]]; then
      packages+=("$package")
    fi
  done < <(find "$work" -maxdepth 1 -type f -name "$pkgname-*.pkg.tar.zst" -print0)
done
((${#packages[@]} > 0)) || { echo "makepkg produced no package" >&2; exit 1; }
python3 "$GITHUB_WORKSPACE/scripts/validate-package.py" "$pkgbase" --check-dependencies "${packages[@]}"
# Deviation gate before copying: a refused build's packages must not land
# in the output directory where a caller uploading artifacts on failure
# would publish exactly what was refused.  Evidence is already there.
if [[ -n "$deviation" && "${ALLOW_EPHEMERAL_REPAIR:-0}" != "1" ]]; then
  echo "::error::$pkgbase only built with an uncommitted deviation ($deviation). The repaired recipe is in artifacts/$pkgbase/repaired-recipe/ and repair-applied.json; commit it (automation opens that PR) and rebuild. Refusing to publish under the unrepaired recipe hash." >&2
  exit 3
fi
[[ ! -L "$output_dir" ]] || { echo "refusing symlinked output path" >&2; exit 2; }
for package in "${packages[@]}"; do
  rm -f "$output_dir/$(basename "$package")"
  cp "$package" "$output_dir/"
done
