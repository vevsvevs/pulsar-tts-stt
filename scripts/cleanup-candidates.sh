#!/bin/bash
# Called only after stable image and main configuration have been verified.
set -euo pipefail
[[ $GITHUB_REPOSITORY == vevsvevs/pulsar-tts-stt ]]
[[ $VERSION =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]
api="repos/$GITHUB_REPOSITORY"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
gh api "$api/branches?per_page=100" --paginate --slurp > "$tmp/branches"
gh api "$api/releases?per_page=100" --paginate --slurp > "$tmp/releases"
gh api "$api/pulls?state=open&per_page=100" --paginate --slurp > "$tmp/pulls"
jq -e --arg tag "v$VERSION" 'any(.[][]; .tag_name==$tag and .draft==false and .prerelease==false)' "$tmp/releases" >/dev/null
gh api "$api/contents/pulsar/config.yaml?ref=main" --jq .content | base64 -d | grep -Fx "version: \"$VERSION\""
jq -r '.[][] | select(.protected==false and .name!="main") | [.name,.commit.sha] | @tsv' "$tmp/branches" > "$tmp/refs"

candidate() {
  local name=$1 sha=$2 run
  # A manually staged candidate may add a temporary workflow on top
  # of the published sources. Keep branches with any other changes.
  if [[ $name =~ ^candidates/[a-zA-Z0-9._-]+-"$VERSION"$ ]]; then
    local rev
    rev=$(gh api "$api/commits/v$VERSION" --jq .sha) || return 1
    [[ $rev =~ ^[0-9a-f]{40}$ ]] || return 1
    gh api "$api/compare/$rev...$sha" > "$tmp/diff" || return 1
    jq -e --arg rev "$rev" '
      .merge_base_commit.sha==$rev and .behind_by==0 and
      (all(.files[]; .filename==".github/workflows/updates.yml" and .status=="modified"))
    ' "$tmp/diff" >/dev/null || return 1
    gh api "$api/actions/runs?head_sha=$sha&event=push" > "$tmp/runs" || return 1
    jq -e --arg name "$name" --arg sha "$sha" '
      any(.workflow_runs[]; .head_branch==$name and .head_sha==$sha and
        .path==".github/workflows/updates.yml" and .conclusion=="success")
    ' "$tmp/runs" >/dev/null
    return $?
  fi
  [[ $name =~ ^candidates/([0-9]+)-[0-9]+$ ]] || return 1
  run=${BASH_REMATCH[1]}
  gh api "$api/commits/$sha" > "$tmp/commit" || return 1
  jq -e --arg msg "Prepare Pulsar TTS/STT $VERSION" '
    .commit.message==$msg and .commit.author.email=="41898282+github-actions[bot]@users.noreply.github.com"
    and (.parents|length)==1' "$tmp/commit" >/dev/null || return 1
  gh api "$api/actions/runs/$run" > "$tmp/run" || return 1
  jq -e --arg base "$(jq -r '.parents[0].sha' "$tmp/commit")" '
    .status=="completed" and .head_sha==$base and .path==".github/workflows/updates.yml"
    and .head_branch=="main"' "$tmp/run" >/dev/null
}

gh auth setup-git
while IFS=$'\t' read -r name sha; do
  [[ $name != main && $sha =~ ^[0-9a-f]{40}$ ]] || continue
  candidate "$name" "$sha" || continue
  if ! jq -e --arg name "$name" --arg sha "$sha" '
    all(.[][]; (.draft==false and .prerelease==false) or
      (.target_commitish!=$name and .target_commitish!=$sha))' "$tmp/releases" >/dev/null; then
    echo "Keep $name (release)"
    continue
  fi
  if ! jq -e --arg name "$name" 'all(.[][]; .head.ref!=$name and .base.ref!=$name)' "$tmp/pulls" >/dev/null; then
    echo "Keep $name (pull request)"
    continue
  fi
  ref="refs/heads/$name"
  git push --force-with-lease="$ref:$sha" origin ":$ref"
  echo "Удалена временная ветка $name" | tee -a "$GITHUB_STEP_SUMMARY"
done < "$tmp/refs"
