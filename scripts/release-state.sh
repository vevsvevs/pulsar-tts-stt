#!/bin/bash
# Shared checks for the two channels. Stable images are selected by digest.
image=ghcr.io/vevsvevs/pulsar-tts-stt
valid_version() {
  [[ $1 =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
}
app_version() {
  local value
  value=$(sed -n 's/^version: "\([0-9.]*\)"$/\1/p' "$1") || return 1
  valid_version "$value" && echo "$value"
}
next_version() {
  valid_version "$1" && valid_version "$2" || return 1
  python3 - "$1" "$2" <<'PY'
import sys
(a,b,c), dev = [tuple(map(int, v.split("."))) for v in sys.argv[1:]]
print(".".join(map(str, max((a,b,c+1), dev))))
PY
}
pinned_image() {
  local value
  value=$(sed -n 's/^FROM //p' "$1") || return 1
  [[ $value == "$image"@sha256:* && ${value#*@sha256:} =~ ^[0-9a-f]{64}$ ]] && echo "$value"
}
check_heads() {
  local api="repos/$GITHUB_REPOSITORY"
  [[ $(gh api "$api/commits/main" --jq .sha) == "$1" &&
     $(gh api "$api/commits/dev" --jq .sha) == "$2" ]] || {
    echo "::error::История main или dev изменилась. Повторите проверку." >&2
    return 1
  }
}
verify_run() {
  jq -e --slurpfile m "$1" '
    .status=="completed" and .conclusion=="success" and
    .path==".github/workflows/updates.yml" and .head_branch=="main" and
    (.event=="workflow_dispatch" or .event=="schedule") and
    .head_sha==$m[0].base and
    (.id|tostring)==$m[0].run and (.run_attempt|tostring)==$m[0].attempt
  ' "$2" >/dev/null
}
# The tested source is the sole parent of the activation commit. A later
# direct edit in dev requires another full test before it can reach main.
verify_candidate() {
  local dev=$1 version=$2 file=$3 rev source
  valid_version "$version" || return 1
  git show "$dev:dev.json" > "$file" || return 1
  jq -e --arg v "$version" '
    .version==$v and
    ([.base,.revision,.source] | all(test("^[a-f0-9]{40}$"))) and
    ([.run,.attempt] | all(test("^[1-9][0-9]*$"))) and
    (.image|test("^ghcr[.]io/vevsvevs/pulsar-tts-stt@sha256:[0-9a-f]{64}$"))' "$file" >/dev/null || return 1
  rev=$(jq -er .revision "$file") || return 1
  source=$(jq -er .source "$file") || return 1
  [[ $(git show -s --format=%P "$dev") == "$rev" &&
     $(git show -s --format=%P "$rev") == "$source" &&
     $(git show -s --format=%s "$dev") == "Dev $version" ]] || return 1
  git diff --quiet "$rev" "$dev" -- . ':(exclude)dev.json' ':(exclude)Dockerfile' || return 1
  git show "$rev:Dockerfile" | sed "s|^FROM .*|FROM $(jq -er .image "$file")|" |
    cmp - <(git show "$dev:Dockerfile") || return 1
  [[ $(git show "$dev:Dockerfile" | pinned_image /dev/stdin) == "$(jq -er .image "$file")" ]] || return 1
}
