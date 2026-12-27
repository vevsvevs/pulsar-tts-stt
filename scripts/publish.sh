#!/bin/bash
set -euo pipefail
source scripts/release-state.sh
[[ $GITHUB_REPOSITORY == vevsvevs/pulsar-tts-stt && $GITHUB_EVENT_NAME == workflow_dispatch &&
   $GITHUB_REF == refs/heads/main && $GITHUB_ACTOR == "$GITHUB_REPOSITORY_OWNER" ]]
api="repos/$GITHUB_REPOSITORY"
image=ghcr.io/vevsvevs/pulsar-tts-stt
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export DOCKER_CONFIG="$tmp/docker"
mkdir "$DOCKER_CONFIG"
beta=$REQUESTED_BETA
if ! find_manifest "$beta" "$tmp/manifest"; then
  echo "::error::Укажите полный номер проверенной беты из Home Assistant."
  exit 1
fi
version=${beta%-rc.*}
rev=$(jq -er .revision "$tmp/manifest")
base=$(jq -er .base "$tmp/manifest")
run=$(jq -er .run "$tmp/manifest")
attempt=$(jq -er .attempt "$tmp/manifest")
ref=$(jq -er .image "$tmp/manifest")
expected=${ref#*@}
current=$(git rev-parse HEAD)
test "$current" = "$GITHUB_SHA"
test "$(git show -s --format=%P "$rev")" = "$base"
test "$(gh api "$api/commits/main" --jq .sha)" = "$current"
if [[ $current != "$rev" && $current != "$base" ]]; then
  echo "::error::Ветка main изменилась после сборки. Нужна новая бета."
  exit 1
fi
config=pulsar/config.yaml
git show "$rev:$config" > "$tmp/config"
grep -Fx "version: \"$version\"" "$tmp/config"
grep -Fx "image: $image" "$tmp/config"
git show "$base:$config" | python3 -c '
import re,sys
old = re.search(r"^version: \"([0-9.]+)\"", sys.stdin.read(), re.M)[1]
assert tuple(map(int, sys.argv[1].split("."))) > tuple(map(int, old.split(".")))' "$version"
gh api "$api/actions/runs/$run/attempts/$attempt" > "$tmp/run"
verify_run "$tmp/manifest" "$tmp/run"
test "$(docker buildx imagetools inspect "$image:$beta" | awk '/^Digest:/ {print $2}')" = "$expected"
bash scripts/check-index.sh "$ref"
docker pull "$ref"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$ref")" = "$rev"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$ref")" = "$version"
# Test public model availability using only the verified image, without credentials.
docker run --rm --entrypoint python "$ref" -c '
import gigaam as g, model_store
for key in g.V4_PARTS:
    for name, _, size, _ in g.resources(g.CACHE, key):
        assert model_store.probe(g.model_base(key) + name, size) == size'
tag="refs/tags/v$version"
gh auth setup-git
existing=$(git ls-remote --refs origin "$tag" | cut -f1)
[[ -z $existing || $existing == "$rev" ]]
# Check workflow availability before assigning the stable image tag.
# On an idempotent retry main itself already contains those files.
pin=$(workflow_ref "$current" "$rev")
check_workflow_ref "$pin" "$rev"
test "$(gh api "$api/commits/main" --jq .sha)" = "$current"
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
if ! docker buildx imagetools inspect "$image:$version" > "$tmp/stable" 2>"$tmp/error"; then
  grep -Eiq 'not found|manifest unknown|404' "$tmp/error" || { cat "$tmp/error"; exit 1; }
  docker buildx imagetools create --prefer-index=false -t "$image:$version" "$ref"
else
  test "$(awk '/^Digest:/ {print $2}' "$tmp/stable")" = "$expected"
fi
docker logout ghcr.io
test "$(docker buildx imagetools inspect "$image:$version" | awk '/^Digest:/ {print $2}')" = "$expected"
# Both refs advance together. Never force a branch or replace an existing tag.
check_workflow_ref "$pin" "$rev"
git push --atomic origin "$rev:refs/heads/main" "$rev:$tag"
test "$(gh api "$api/commits/main" --jq .sha)" = "$rev"
test "$(gh api "$api/commits/v$version" --jq .sha)" = "$rev"
gh api "$api/contents/$config?ref=main" --jq .content | base64 -d | cmp "$tmp/config" -
retire_workflow_refs "$base" || echo "::warning::Релиз опубликован. Проверьте временные ветки candidates/publish-*."
echo "Pulsar $version доступен в основном канале Home Assistant. Проверена бета $beta, $ref" | tee -a "$GITHUB_STEP_SUMMARY"
