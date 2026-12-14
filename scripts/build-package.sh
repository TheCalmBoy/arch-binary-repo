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
retry runuser -u builder -- bash -c 'cd "$1" && SRCDEST="$1/sources" makepkg "${@:2}"' _ "$work" "${makepkg_flags[@]}"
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
