#!/usr/bin/env bash
# Provision GitHub Protected Environments for authenticated Stage 1 release metadata
# (aurora-installer#488). Dry run by default; pass --apply to create/update them.
set -euo pipefail

org=aurora-silicon
repo=aurora-distributions
apply=false
reviewers=()

while (($#)); do
  case "$1" in
    --org) org=$2; shift 2 ;;
    --repo) repo=$2; shift 2 ;;
    --reviewer) reviewers+=("$2"); shift 2 ;;
    --apply) apply=true; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

((${#reviewers[@]})) || {
  echo "at least one --reviewer LOGIN is required for stage1-metadata-stable and stage1-metadata-beta" >&2
  exit 2
}

reviewer_json=$(for login in "${reviewers[@]}"; do
  id=$(gh api "users/$login" --jq .id)
  printf '{"type":"User","id":%s}\n' "$id"
done | jq -s .)

environment() {
  local name=$1 with_reviewers=$2 body
  if [[ $with_reviewers == yes ]]; then
    body=$(jq -n --argjson reviewers "$reviewer_json" \
      '{wait_timer: 0, prevent_self_review: false, reviewers: $reviewers,
        deployment_branch_policy: {protected_branches: false, custom_branch_policies: true}}')
  else
    body='{"wait_timer":0,"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}'
  fi
  echo "== $org/$repo: environment $name (reviewers: $with_reviewers, branch: main)"
  if [[ $apply == true ]]; then
    gh api --method PUT "repos/$org/$repo/environments/$name" --input - <<< "$body" >/dev/null
    existing=$(gh api "repos/$org/$repo/environments/$name/deployment-branch-policies" \
      --jq '[.branch_policies[].name] | join(" ")')
    if [[ " $existing " != *" main "* ]]; then
      gh api --method POST "repos/$org/$repo/environments/$name/deployment-branch-policies" \
        -f name=main -f type=branch >/dev/null
    fi
  fi
}

environment stage1-metadata-stable  yes
environment stage1-metadata-beta    yes
environment stage1-metadata-nightly no
environment stage1-metadata-edge    no

cat <<'EOF'

For each channel, provision a dedicated Ed25519 and ML-DSA-65 pair.
Have the offline root certify both public halves and sign the revocation list.
Keep private PEMs out of git. Set STAGE1_METADATA_SIGNING_KEY (Ed25519)
and STAGE1_METADATA_MLDSA_SIGNING_KEY (ML-DSA-65) only in the matching
stage1-metadata-<channel> environment. See docs/stage1-hybrid.md.
EOF
[[ $apply == true ]] || echo $'\nDry run: nothing was changed. Re-run with --apply.'
