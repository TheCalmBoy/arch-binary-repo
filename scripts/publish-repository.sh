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
