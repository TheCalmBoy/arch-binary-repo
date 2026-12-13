#!/usr/bin/env bash
set -euo pipefail

: "${REPO_BASE_URL:?set REPO_BASE_URL to the GitHub Release assets URL}"
repo_name=${REPO_NAME:-myrepo}
[[ "$repo_name" =~ ^[A-Za-z0-9._+-]+$ ]] || { echo "invalid repository name" >&2; exit 2; }
site="$GITHUB_WORKSPACE/site"
repo_dir="$GITHUB_WORKSPACE/repository"
mkdir -p "$site" "$repo_dir"

mapfile -t packages < <(find "$GITHUB_WORKSPACE/incoming" -type f -name '*.pkg.tar.zst' -print | sort)
if ((${#packages[@]} == 0)); then
  echo "published=false" >> "$GITHUB_OUTPUT"
  echo "No package changed; leaving the published repository unchanged."
  exit 0
fi
: "${REPO_GPG_PRIVATE_KEY:?set the Actions secret REPO_GPG_PRIVATE_KEY}"
: "${REPO_GPG_KEY_ID:?set the Actions variable REPO_GPG_KEY_ID}"
umask 077
printf '%s' "$REPO_GPG_PRIVATE_KEY" | gpg --batch --import
unset REPO_GPG_PRIVATE_KEY
gpg --batch --list-secret-keys "$REPO_GPG_KEY_ID" >/dev/null
python "$GITHUB_WORKSPACE/scripts/restore-previous.py" "$REPO_BASE_URL" "$repo_name" "$repo_dir"

declare -A updated_bases=()
declare -A new_packages=()
declare -A replaced_packages=()
for package in "${packages[@]}"; do
  info=$(bsdtar -xOf "$package" .PKGINFO)
  pkgbase=$(awk -F ' = ' '$1 == "pkgbase" {print $2; exit}' <<< "$info")
  pkgname=$(awk -F ' = ' '$1 == "pkgname" {print $2; exit}' <<< "$info")
  updated_bases["$pkgbase"]=1
  new_packages["$pkgbase:$pkgname"]=1
  while IFS= read -r replacement; do
    replacement_name=${replacement%%[<=>]*}
    [[ "$replacement_name" =~ ^[A-Za-z0-9@._+-]+$ ]] && replaced_packages["$replacement_name"]=1
  done < <(awk -F ' = ' '$1 == "replaces" {print $2}' <<< "$info")
done

stale_names=()
stale_files=()
shopt -s nullglob
for existing in "$repo_dir"/*.pkg.tar.zst; do
  info=$(bsdtar -xOf "$existing" .PKGINFO)
  old_base=$(awk -F ' = ' '$1 == "pkgbase" {print $2; exit}' <<< "$info")
  old_name=$(awk -F ' = ' '$1 == "pkgname" {print $2; exit}' <<< "$info")
  if { [[ -n "${updated_bases[$old_base]+x}" && -z "${new_packages[$old_base:$old_name]+x}" ]] ||
       [[ -n "${replaced_packages[$old_name]+x}" ]]; }; then
    stale_names+=("$old_name")
    stale_files+=("$existing")
  fi
done
if ((${#stale_names[@]})); then
  repo-remove --remove --sign --key "$REPO_GPG_KEY_ID" "$repo_dir/$repo_name.db.tar.zst" "${stale_names[@]}"
  for package in "${stale_files[@]}"; do
    rm -f "$package" "$package.sig"
  done
fi

db_packages=()
for package in "${packages[@]}"; do
  python "$GITHUB_WORKSPACE/scripts/validate-package.py" "$(bsdtar -xOf "$package" .PKGINFO | awk -F ' = ' '$1 == "pkgbase" {print $2; exit}')" "$package"
  gpg --batch --yes --local-user "$REPO_GPG_KEY_ID" --detach-sign "$package"
  cp "$package" "$repo_dir/"
  cp "$package.sig" "$repo_dir/"
  db_packages+=("$repo_dir/$(basename "$package")")
done

db_path="$repo_dir/$repo_name.db.tar.zst"
repo-add --sign --key "$REPO_GPG_KEY_ID" -R "$db_path" "${db_packages[@]}"

# GitHub Release assets are flat files; publish repo-add's aliases as regular files.
for path in "$repo_dir/$repo_name.db" "$repo_dir/$repo_name.db.sig" "$repo_dir/$repo_name.files" "$repo_dir/$repo_name.files.sig"; do
  if [[ -L "$path" ]]; then
    temporary="$path.copy"
    cp -L "$path" "$temporary"
    mv -f "$temporary" "$path"
  fi
done
gpg --batch --armor --export "$REPO_GPG_KEY_ID" > "$site/repo-key.asc"
python "$GITHUB_WORKSPACE/scripts/generate-dashboard.py" "$repo_dir" "${packages[@]}"
cp "$GITHUB_WORKSPACE/status.json" "$site/status.json"
cp "$GITHUB_WORKSPACE/index.html" "$site/index.html"
echo "published=true" >> "$GITHUB_OUTPUT"
