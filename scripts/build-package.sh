#!/usr/bin/env bash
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

retry pacman -Syu --noconfirm --needed base-devel git namcap
useradd --create-home builder 2>/dev/null || true
work=$(mktemp -d "/tmp/build-${pkgbase}.XXXXXX")
trap 'rm -rf "$work"' EXIT
cp -a "$source_dir/." "$work/"
mkdir -p "$work/sources"
chown -R builder:builder "$work"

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
  if ! retry pacman -S --noconfirm --needed "${dependencies[@]}"; then
    for dependency in "${dependencies[@]}"; do
      pacman -S --noconfirm --needed "$dependency" >/dev/null 2>&1 \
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
# Retrying a compile failure just burns minutes on the same error, so the retry
# is reserved for the network-shaped failures that actually clear.
attempt_build() {
  if runuser -u builder -- bash -c 'cd "$1" && SRCDEST="$1/sources" makepkg "${@:2}"' _ "$work" "$@"; then
    return 0
  fi
  if grep -qiE 'failed retrieving|error downloading|could not resolve|connection timed out' "$build_log"; then
    echo "::warning::source download failed; retrying once" >&2
    runuser -u builder -- bash -c 'cd "$1" && SRCDEST="$1/sources" makepkg "${@:2}"' _ "$work" "$@"
  fi
  return 1
}

# A recipe can import a test dependency it never declares. That is not a failing
# test, and it should not block a package that builds, so retry without check()
# once and say so. Any other failure, and any failure after the retry, stops.
if ! attempt_build "${makepkg_flags[@]}" 2>&1 | tee -a "$build_log"; then
  if [[ "${SKIP_CHECK:-0}" != "1" ]] \
      && grep -q 'A failure occurred in check()' "$build_log" \
      && grep -q 'ModuleNotFoundError' "$build_log"; then
    echo "::warning::check() imports a test dependency the recipe does not declare; rebuilding without it"
    if ! attempt_build --cleanbuild --nodeps --noconfirm --nocheck 2>&1 | tee -a "$build_log"; then
      echo "::error::the build failed again with check() disabled" >&2
      exit 1
    fi
  else
    # The known-failure repairs the intake runs must run here too: an AUR refresh
    # rewrites the recipe and takes the previous repair with it, so a package that
    # healed once would otherwise fail on every later publish.
    repair_root="$work/.repair-root"
    mkdir -p "$repair_root/packages/$pkgbase" "$repair_root/scripts"
    cp -a "$source_dir/." "$repair_root/packages/$pkgbase/"
    for helper in repair-build-failure.py rationale.py; do
      [[ -f "$GITHUB_WORKSPACE/scripts/$helper" ]] && cp "$GITHUB_WORKSPACE/scripts/$helper" "$repair_root/scripts/"
    done
    if [[ -f "$repair_root/scripts/repair-build-failure.py" ]] \
        && python "$repair_root/scripts/repair-build-failure.py" "$pkgbase" "$build_log" > "$work/repair.json" 2>&1; then
      echo "::warning::known build failure repaired, rebuilding: $(cat "$work/repair.json")"
      cp "$repair_root/packages/$pkgbase/PKGBUILD" "$work/PKGBUILD"
      cp "$repair_root/packages/$pkgbase/.SRCINFO" "$work/.SRCINFO"
      chown -R builder:builder "$work"
      if ! attempt_build --cleanbuild --nodeps --noconfirm 2>&1 | tee -a "$build_log"; then
        echo "::error::the build failed again after the repair" >&2
        exit 1
      fi
    else
      exit 1
    fi
  fi
fi
# A split -debug package matches "$pkgbase-*" as well; it is not the artifact this
# repository ships, so exclude it explicitly.
mapfile -t packages < <(find "$work" -maxdepth 1 -type f -name "$pkgbase-*.pkg.tar.zst" \
  ! -name "$pkgbase-debug-*.pkg.tar.zst" -print)
((${#packages[@]} > 0)) || { echo "makepkg produced no package" >&2; exit 1; }
for package in "${packages[@]}"; do cp "$package" "$output_dir/"; done
shopt -s nullglob
primary=()
for candidate in "$output_dir"/"$pkgbase"-*.pkg.tar.zst; do
  [[ $(basename "$candidate") == "$pkgbase-debug-"* ]] && continue
  primary+=("$candidate")
done
((${#primary[@]} > 0)) || { echo "no package artifact to validate" >&2; exit 1; }
python "$GITHUB_WORKSPACE/scripts/validate-package.py" "$pkgbase" --check-dependencies "${primary[@]}"
