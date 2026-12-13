#!/usr/bin/env bash
set -euo pipefail

: "${REPO_BASE_URL:?set REPO_BASE_URL to the GitHub Pages site URL}"
repo_name=${REPO_NAME:-myrepo}
[[ "$repo_name" =~ ^[A-Za-z0-9._+-]+$ ]] || { echo "invalid repository name" >&2; exit 2; }
site="$GITHUB_WORKSPACE/site"
arch_dir="$site/x86_64"
mkdir -p "$arch_dir"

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
python "$GITHUB_WORKSPACE/scripts/restore-previous.py" "$REPO_BASE_URL" "$repo_name" "$arch_dir"

db_packages=()
for package in "${packages[@]}"; do
  python "$GITHUB_WORKSPACE/scripts/validate-package.py" "$(bsdtar -xOf "$package" .PKGINFO | awk -F ' = ' '$1 == "pkgbase" {print $2; exit}')" "$package"
  gpg --batch --yes --local-user "$REPO_GPG_KEY_ID" --detach-sign "$package"
  cp "$package" "$arch_dir/"
  cp "$package.sig" "$arch_dir/"
  db_packages+=("$arch_dir/$(basename "$package")")
done

db_path="$arch_dir/$repo_name.db.tar.zst"
repo-add --sign --key "$REPO_GPG_KEY_ID" -R "$db_path" "${db_packages[@]}"

# Static hosts may not preserve the symlinks repo-add creates; publish both names as regular files.
for path in "$arch_dir/$repo_name.db" "$arch_dir/$repo_name.db.sig" "$arch_dir/$repo_name.files" "$arch_dir/$repo_name.files.sig"; do
  if [[ -L "$path" ]]; then
    temporary="$path.copy"
    cp -L "$path" "$temporary"
    mv -f "$temporary" "$path"
  fi
done
gpg --batch --armor --export "$REPO_GPG_KEY_ID" > "$site/repo-key.asc"
python "$GITHUB_WORKSPACE/scripts/generate-dashboard.py" "$arch_dir" "${packages[@]}"
echo "published=true" >> "$GITHUB_OUTPUT"
