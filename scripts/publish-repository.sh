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
# Operator escape hatches wired from the workflow inputs
# (allow_first_publish / allow_mass_deletion); restore-previous.py
# and the planner read them from the environment.  A typo'd value
# must fail here, not silently read as "not allowed" downstream.
for flag in ARCH_REPO_ALLOW_FIRST_PUBLISH ARCH_REPO_ALLOW_MASS_DELETION; do
  case "${!flag:-}" in
    ""|1) ;;
    *) echo "$flag must be 1 or unset, got '${!flag}'" >&2; exit 2 ;;
  esac
done
[[ "$repo_name" =~ ^[a-z0-9][a-z0-9._+-]*$ && "$repo_name" != *".."* ]] || { echo "invalid repository name" >&2; exit 2; }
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
# Capture every plan field with a checked producer status BEFORE any
# validation/signing/mutation.  Process substitution (< <(...)) hides
# the producer's exit code: a crashing shell-lines used to read as
# "zero groups to validate" and the script signed unvalidated input.
plan_tmp=$(mktemp -d)
trap 'rm -rf "$plan_tmp"' EXIT
plan_field() {
  if ! python "$scripts_dir/catalog_allowlist.py" shell-lines "$plan_file" "$1" > "$plan_tmp/$1"; then
    echo "publish plan field '$1' could not be read; refusing to sign" >&2
    exit 1
  fi
}
for field in decision remove_names delete_files incoming_paths incoming_groups; do
  plan_field "$field"
done
decision=$(cat "$plan_tmp/decision")
mapfile -t remove_names < "$plan_tmp/remove_names"
mapfile -t delete_files < "$plan_tmp/delete_files"
mapfile -t incoming_paths < "$plan_tmp/incoming_paths"
mapfile -t incoming_groups < "$plan_tmp/incoming_groups"
# Confinement: the planner is trusted, but the signing script is the
# last deterministic gate -- names must not become options, deletions
# must stay in repo_dir, incoming must stay in incoming_dir with
# unique basenames (no clobber after signing).
for name in "${remove_names[@]}"; do
  [[ "$name" =~ ^[a-z0-9][a-z0-9@._+-]*$ && "$name" != *".."* ]] || { echo "invalid remove name: $name" >&2; exit 1; }
done
for package in "${delete_files[@]}"; do
  [[ "$package" == "$repo_dir"/*.pkg.tar.zst && "$package" != *".."* ]] || { echo "delete path outside repository: $package" >&2; exit 1; }
done
declare -A seen_basenames=()
for package in "${incoming_paths[@]}"; do
  [[ "$package" == "$incoming_dir"/* && "$package" != *".."* ]] || { echo "incoming path outside incoming dir: $package" >&2; exit 1; }
  base=$(basename "$package")
  [[ -z "${seen_basenames[$base]:-}" ]] || { echo "duplicate incoming basename: $base" >&2; exit 1; }
  seen_basenames[$base]=1
done
if ((${#incoming_paths[@]})) && ((${#incoming_groups[@]} == 0)); then
  echo "publish plan has incoming artifacts but no validation groups; refusing to sign" >&2
  exit 1
fi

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
validated_groups=0
for group in "${incoming_groups[@]}"; do
  [[ -n "$group" ]] || continue
  IFS=$'\t' read -r -a fields <<< "$group"
  python "$scripts_dir/validate-package.py" "${fields[0]}" "${fields[@]:1}"
  validated_groups=$((validated_groups + 1))
done
if ((validated_groups != ${#incoming_groups[@]})); then
  echo "validated $validated_groups of ${#incoming_groups[@]} incoming groups; refusing to sign" >&2
  exit 1
fi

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

# Materialize .db/.files (and .tar.zst twins) as real files.  Restore
# provides both databases; repo-add/repo-remove refresh them when they
# run, but a status-only publish runs neither -- the uploaded set must
# still contain the restored db AND files db, never a reset/empty one.
for kind in db files; do
  for suffix in "" ".sig"; do
    tar_path="$repo_dir/$repo_name.$kind.tar.zst$suffix"
    link_path="$repo_dir/$repo_name.$kind$suffix"
    if [[ -L "$link_path" ]]; then
      temporary=$(mktemp "$repo_dir/.materialize.XXXXXX")
      cp -L "$link_path" "$temporary"
      mv -f "$temporary" "$link_path"
    fi
    if [[ ! -f "$link_path" && -f "$tar_path" ]]; then
      cp "$tar_path" "$link_path"
    fi
    if [[ ! -f "$tar_path" && -f "$link_path" ]]; then
      cp "$link_path" "$tar_path"
    fi
    if [[ ! -f "$link_path" || ! -f "$tar_path" ]]; then
      echo "repository $kind database is missing ($link_path); refusing to publish a reset database" >&2
      exit 1
    fi
  done
done
gpg --batch --armor --export "$REPO_GPG_KEY_ID" > "$site/repo-key.asc"
python "$scripts_dir/generate-dashboard.py" "$repo_dir" "${incoming_paths[@]}"
cp "$GITHUB_WORKSPACE/status.json" "$site/status.json"
cp "$GITHUB_WORKSPACE/index.html" "$site/index.html"
cp "$evidence_file" "$site/publish-evidence.json"
echo "published=true" >> "$output_file"
