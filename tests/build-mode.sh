#!/bin/bash
# Real Git history, local stand-ins for successful Actions and the public index.
set -euo pipefail
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
unset GIT_INDEX_FILE GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_CONFIG_COUNT MOCK_RESULT
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ALLOW_PROTOCOL=file
export SCOPE=pinned GITHUB_EVENT_NAME=workflow_dispatch TARGET_VERSION=1.1.3
export GITHUB_REPOSITORY=vevsvevs/pulsar-tts-stt GITHUB_OUTPUT="$tmp/output"
export GITHUB_STEP_SUMMARY="$tmp/summary" BASE_SHA="$(printf '%040x' 1)"
mkdir -p "$tmp/dev"/{scripts,runtime}
cp scripts/{build-mode.sh,release-state.sh,check-index.sh,changes.py} "$tmp/dev/scripts/"
cd "$tmp/dev"
git init -qb dev
git config user.name test
git config user.email test@example.org
gh() {
  [[ $* =~ ^api\ repos/$GITHUB_REPOSITORY/actions/runs/([0-9]+)/attempts/1$ ]] || return 1
  jq -n --argjson id "${BASH_REMATCH[1]}" --arg base "$BASE_SHA" --arg result "${MOCK_RESULT:-success}" \
    '{id:$id,run_attempt:1,head_sha:$base,head_branch:"main",event:"workflow_dispatch",
      path:".github/workflows/updates.yml",status:"completed",conclusion:$result}'
}
docker() {
  [[ $* == 'buildx imagetools inspect --raw ghcr.io/vevsvevs/pulsar-tts-stt@sha256:'* ]] || return 1
  jq -n '{manifests:[("amd64","arm64") | {digest:.,platform:{os:"linux",architecture:.}}]}'
}
export -f gh docker

plan() {
  git add -A
  git commit --allow-empty -qm 'Edit'
  SOURCE=$(git rev-parse HEAD)
  export SOURCE
  git commit --allow-empty -qm "Test Dev $TARGET_VERSION"
}
expect() {
  local mode=$1 origin=${2:-}
  : > "$GITHUB_OUTPUT"
  bash scripts/build-mode.sh > "$tmp/log"
  if ! grep -Fxq "mode=$mode" "$GITHUB_OUTPUT" || ! grep -Fxq "origin=$origin" "$GITHUB_OUTPUT"; then
    echo "Expected $mode from $origin" >&2
    cat "$tmp/log" "$GITHUB_OUTPUT" >&2
    exit 1
  fi
  if [[ -n $origin ]]; then
    grep -Fxq "parent_image=$(git show "$origin:dev.json" | jq -r .image)" "$GITHUB_OUTPUT"
    grep -Fxq "parent_revision=$(git show "$origin:dev.json" | jq -r .revision)" "$GITHUB_OUTPUT"
  fi
}
activate() {
  local mode=$1 origin=${2:-} ref
  ((++run))
  ref="ghcr.io/vevsvevs/pulsar-tts-stt@sha256:$(printf '%064x' "$run")"
  if [[ $mode == docs ]]; then ref=$(jq -r .image dev.json); fi
  jq -n --arg version "$TARGET_VERSION" --arg base "$BASE_SHA" --arg source "$SOURCE" \
    --arg revision "$(git rev-parse HEAD)" --arg image "$ref" --arg run "$run" \
    --arg mode "$mode" --arg origin "$origin" \
    '{version:$version,base:$base,source:$source,revision:$revision,image:$image,run:$run,attempt:"1"}
     + (if $mode=="legacy" then {} else {mode:$mode,origin:$origin} end)' > dev.json
  echo "FROM $ref" > Dockerfile
  git add dev.json Dockerfile
  git commit -qm "Dev $TARGET_VERSION"
}

run=0
echo 'version: "1.1.3"' > config.yaml
echo 'FROM initial' > Dockerfile
echo 'echo test' > scripts/boot.sh
chmod +x scripts/boot.sh
plan
expect full
activate legacy
base=$(git rev-parse HEAD)
echo '# only test code' >> scripts/boot.sh
echo '# only test selection' >> scripts/changes.py
plan
expect runtime "$base"
chmod -x scripts/boot.sh
plan
expect full
git checkout -q --detach "$base"
echo 'echo test' > scripts/build-gigaedge.sh
plan
expect full
git checkout -q --detach "$base"
echo code > runtime/monitor.py
plan
expect runtime "$base"
activate runtime "$base"
code=$(git rev-parse HEAD)
echo first > runtime/monitor.html
plan
expect ui "$code"
MOCK_RESULT=failure expect full
SCOPE=all expect full
GITHUB_EVENT_NAME=schedule expect full
BASE_SHA="$(printf '%040x' 2)" expect full
activate ui "$code"
echo second > runtime/monitor.html
echo settings > runtime/settings.html
plan
expect ui "$code"
activate ui "$code"
ui=$(git rev-parse HEAD)
echo docs > DOCS.md
plan
expect docs "$ui"
activate docs "$ui"
echo change >> runtime/monitor.py
plan
expect runtime "$base"
# Earlier edits and changes generated while preparing the plan both count.
echo changed > runtime/frontend_contract.py
git add runtime/frontend_contract.py
git commit -qm 'Model input'
echo third > runtime/monitor.html
plan
expect full
git checkout -q --detach "$ui"
echo lock > pins.lock
git add pins.lock
SOURCE=$ui
git commit -qm "Test Dev $TARGET_VERSION"
expect full
git checkout -q --detach "$ui"
ln -sf monitor.py runtime/monitor.html
plan
expect full
git checkout -q --detach "$ui"
echo '# drift' >> Dockerfile
plan
expect full
git checkout -q --detach "$ui"
echo '{}' > dev.json
plan
expect full
git checkout -q --detach "$ui"
export TARGET_VERSION=1.1.4
echo 'version: "1.1.4"' > config.yaml
plan
expect full
echo 'Verified build selection, bounded image ancestry and conservative fallbacks'
