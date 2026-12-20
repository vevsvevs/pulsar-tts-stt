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

# One-time migration of the already published 1.0.1 release.
if [[ $VERSION == 1.0.1 ]]; then
  test "$(gh api "$api/commits/v1.0.1" --jq .sha)" = a64e0efb8dc13bf9195a88655457fb0a07805d26
  gh api "$api/releases/tags/v1.0.1" > "$tmp/stable"
  jq -e '(.immutable!=true and .draft==false and .prerelease==false)
    and any(.assets[]; .name=="Audio.zip" and .size>0)' "$tmp/stable"
  # Only remove exact duplicates of the original build files.
  for asset in beta.json image.txt report.md; do
    if jq -e --arg name "$asset" 'any(.assets[]; .name==$name)' "$tmp/stable" >/dev/null; then
      gh release download v1.0.1 -p "$asset" -D "$tmp/stable-files"
      gh release download v1.0.1-rc.1 -p "$asset" -D "$tmp/rc-files"
      cmp "$tmp/stable-files/$asset" "$tmp/rc-files/$asset"
    fi
  done
  for asset in beta.json image.txt report.md; do
    if [[ -f $tmp/stable-files/$asset ]]; then
      id=$(jq -er --arg name "$asset" '.assets[]|select(.name==$name)|.id' "$tmp/stable")
      [[ $id =~ ^[0-9]+$ ]]
      gh api -X DELETE "$api/releases/assets/$id"
    fi
  done
  gh api "$api/releases/tags/v1.0.1" | jq -e '[.assets[].name]==["Audio.zip"]'
  echo 'v1.0.1 · Audio.zip verified'
fi
