#!/bin/bash
# Called only after the new catalog and its source parent are reachable.
set -euo pipefail
[[ $GITHUB_REPOSITORY == vevsvevs/pulsar-tts-stt ]]
api="repos/$GITHUB_REPOSITORY"
test "$(gh api "$api/commits/beta" --jq '.parents[1].sha')" = "$REV"
gh auth setup-git
retire() {
  local name=$1 sha=$2 ref="refs/heads/$1"
  [[ $name =~ ^candidates/([0-9]+-[0-9]+-(plan|final)|manual-[A-Za-z0-9._-]+)$ && $sha =~ ^[0-9a-f]{40}$ ]]
  [[ $(git ls-remote --heads origin "$ref" | cut -f1) == "$sha" ]] || return 0
  test "$(gh api "$api/pulls?state=open&head=$GITHUB_REPOSITORY_OWNER:$name" --jq length)" = 0 || return 0
  git push --force-with-lease="$ref:$sha" origin ":$ref"
}
prefix="candidates/$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
retire "$prefix-plan" "$PLAN_SHA"
if [[ $PLAN_SHA != "$REV" ]]; then retire "$prefix-final" "$REV"; fi
if [[ $GITHUB_EVENT_NAME == push && $GITHUB_REF_NAME == candidates/manual-* ]]; then
  retire "$GITHUB_REF_NAME" "$GITHUB_SHA"
fi
