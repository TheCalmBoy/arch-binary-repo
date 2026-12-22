set -euo pipefail

# Deterministic publish: catalog_allowlist.py decides, this script only
# executes.  Signing is bound to the git catalog (.SRCINFO pkgbase /
# pkgname / version / arch / declared relations); extras, downgrades and
# same-version rewrites are rejected before anything is signed or
# removed, and packages deleted from the catalog are repo-removed and
# pruned even when no new package was built.  Artifact-declared
# "replaces" is never honoured here: only absence from the catalog
# removes a package.  Every run prints an evidence bundle (catalog,
# incoming/previous metadata and hashes, status, diff, fix hints) and
# writes publish-evidence.json for LLM-fallback diagnosis.  No human
# review and no model sits in this decision path.

: "${REPO_BASE_URL:?set REPO_BASE_URL to the GitHub Release assets URL}"
: "${GITHUB_WORKSPACE:?set GITHUB_WORKSPACE}"
repo_name=${REPO_NAME:-myrepo}
[[ "$repo_name" =~ ^[A-Za-z0-9._+-]+$ ]] || { echo "invalid repository name" >&2; exit 2; }
site="$GITHUB_WORKSPACE/site"
repo_dir="$GITHUB_WORKSPACE/repository"
incoming_dir="$GITHUB_WORKSPACE/incoming"
scripts_dir="$GITHUB_WORKSPACE/scripts"
output_file=${GITHUB_OUTPUT:-/dev/null}
plan_file="$GITHUB_WORKSPACE/publish-plan.json"
evidence_file="$GITHUB_WORKSPACE/publish-evidence.json"
mkdir -p "$site" "$repo_dir" "$incoming_dir"

: "${REPO_GPG_PRIVATE_KEY:?set the Actions secret REPO_GPG_PRIVATE_KEY}"
: "${REPO_GPG_KEY_ID:?set the Actions variable REPO_GPG_KEY_ID}"
umask 077
printf '%s' "$REPO_GPG_PRIVATE_KEY" | gpg --batch --import
unset REPO_GPG_PRIVATE_KEY
gpg --batch --list-secret-keys "$REPO_GPG_KEY_ID" >/dev/null
# Restore (and signature-verify) the previously published repository
# even when nothing new was built: deletion propagation and the
# downgrade guard both need the authoritative published state.
python "$scripts_dir/restore-previous.py" "$REPO_BASE_URL" "$repo_name" "$repo_dir"

if ! python "$scripts_dir/catalog_allowlist.py" plan \
      --root "$GITHUB_WORKSPACE" \
      --incoming-dir "$incoming_dir" \
      --repo-dir "$repo_dir" \
      --status "$GITHUB_WORKSPACE/status.json" \
      --out "$plan_file" \
      --evidence-out "$evidence_file"; then
  echo "publish rejected by the catalog allowlist planner; see the evidence bundle above" >&2
  exit 1
fi
plan_field() {
  python "$scripts_dir/catalog_allowlist.py" shell-lines "$plan_file" "$1"
}
decision=$(plan_field decision)
mapfile -t remove_names < <(plan_field remove_names)
mapfile -t delete_files < <(plan_field delete_files)
mapfile -t incoming_paths < <(plan_field incoming_paths)

if [[ "$decision" == "noop" ]]; then
  echo "published=false" >> "$output_file"
  echo "Catalog and published repository already agree; leaving the published repository unchanged."
  exit 0
fi
[[ "$decision" == "publish" ]] || { echo "unknown publish decision: $decision" >&2; exit 1; }

db_path="$repo_dir/$repo_name.db.tar.zst"
if ((${#remove_names[@]})) && [[ ! -f "$db_path" ]]; then
  echo "publish plan removes ${remove_names[*]} but $db_path does not exist; refusing to guess" >&2
  exit 1
fi
if ((${#incoming_paths[@]} == 0 && ${#remove_names[@]} == 0)) && [[ ! -f "$db_path" ]]; then
  echo "publish plan only refreshes status but $db_path does not exist; refusing to guess" >&2
  exit 1
fi

# Validate every incoming artifact against its git catalog entry before
# mutating anything.  The expected pkgbase comes from the planner's
# catalog binding, never from the artifact's own .PKGINFO.
while IFS= read -r group; do
  [[ -n "$group" ]] || continue
  IFS=$'\t' read -r -a fields <<< "$group"
  python "$scripts_dir/validate-package.py" "${fields[0]}" "${fields[@]:1}"
done < <(plan_field incoming_groups)

# Deletion propagation: packages (or split members) that left the
# catalog are removed from the signed database and pruned from disk.
if ((${#remove_names[@]})); then
  echo "Removing deleted package(s) from the repository: ${remove_names[*]}"
  repo-remove --remove --sign --key "$REPO_GPG_KEY_ID" "$db_path" "${remove_names[@]}"
fi
for package in "${delete_files[@]}"; do
  rm -f "$package" "$package.sig"
done

db_packages=()
for package in "${incoming_paths[@]}"; do
  gpg --batch --yes --local-user "$REPO_GPG_KEY_ID" --detach-sign "$package"
  cp "$package" "$repo_dir/"
  cp "$package.sig" "$repo_dir/"
  db_packages+=("$repo_dir/$(basename "$package")")
done
if ((${#db_packages[@]})); then
  repo-add --sign --key "$REPO_GPG_KEY_ID" -R "$db_path" "${db_packages[@]}"
fi

for path in "$repo_dir/$repo_name.db" "$repo_dir/$repo_name.db.sig" "$repo_dir/$repo_name.files" "$repo_dir/$repo_name.files.sig"; do
  if [[ -L "$path" ]]; then
    temporary="$path.copy"
    cp -L "$path" "$temporary"
    mv -f "$temporary" "$path"
  fi
done
gpg --batch --armor --export "$REPO_GPG_KEY_ID" > "$site/repo-key.asc"
python "$scripts_dir/generate-dashboard.py" "$repo_dir" "${incoming_paths[@]}"
cp "$GITHUB_WORKSPACE/status.json" "$site/status.json"
cp "$GITHUB_WORKSPACE/index.html" "$site/index.html"
cp "$evidence_file" "$site/publish-evidence.json"
echo "published=true" >> "$output_file"
