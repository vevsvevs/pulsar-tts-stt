#!/bin/bash
set -euo pipefail
source scripts/release-state.sh
[[ $GITHUB_REPOSITORY == vevsvevs/pulsar-tts-stt ]]
if [[ ${CHECK_ONLY:-false} != true ]]; then
  [[ $GITHUB_EVENT_NAME == workflow_dispatch && $GITHUB_REF == refs/heads/main &&
     $GITHUB_ACTOR == "$GITHUB_REPOSITORY_OWNER" && $GITHUB_SHA == "$(git rev-parse HEAD)" ]]
fi
api="repos/$GITHUB_REPOSITORY"
image=ghcr.io/vevsvevs/pulsar-tts-stt
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export DOCKER_CONFIG="$tmp/docker"
mkdir "$DOCKER_CONFIG"
version=$REQUESTED_BETA
current=$(git rev-parse HEAD)
test "$(gh api "$api/commits/main" --jq .sha)" = "$current"
config=pulsar/config.yaml
if [[ $version == 1.1.2 ]]; then
  if [[ -f .github/approved-1.1.2 ]]; then
    rev=$(git rev-parse --verify refs/remotes/origin/candidates/promote-1.1.2-final)
  else
    rev=$current  # allow an idempotent retry of the same promoted tree
  fi
  if ! approved_112 "$current" "$rev" "$tmp/manifest"; then
    echo "::error::Не удалось подтвердить подготовленный выпуск 1.1.2. Старый тег использовать нельзя."
    exit 1
  fi
  registry_tag=$(jq -er .diagnostic_tag "$tmp/manifest")
else
  if ! find_manifest "$version" "$tmp/manifest"; then
    echo "::error::Укажите номер проверенной беты из Home Assistant."
    exit 1
  fi
  rev=$(jq -er .revision "$tmp/manifest")
  registry_tag="$image:$version"
fi
built=$(jq -er .revision "$tmp/manifest")
base=$(jq -er .base "$tmp/manifest")
run=$(jq -er .run "$tmp/manifest")
attempt=$(jq -er .attempt "$tmp/manifest")
ref=$(jq -er .image "$tmp/manifest")
expected=${ref#*@}
test "$(git show -s --format=%P "$built")" = "$base"
if [[ $current != "$rev" && $(git show -s --format=%P "$rev") != "$current" ]]; then
  echo "::error::Ветка main изменилась после подготовки. Нужна новая бета."
  exit 1
fi
git show "$rev:$config" > "$tmp/config"
grep -Fx "version: \"$version\"" "$tmp/config"
grep -Fx 'slug: pulsar_tts_stt' "$tmp/config"
if [[ $version != 1.1.2 ]]; then grep -Fx "image: $image" "$tmp/config"; fi
git show "$rev:pulsar/CHANGELOG.md" | sed -n '1p' | grep -Fx "## $version"
git show "$base:$config" | python3 -c '
import re,sys
old = re.search(r"^version: \"([0-9.]+)\"", sys.stdin.read(), re.M)[1]
assert tuple(map(int, sys.argv[1].split("."))) > tuple(map(int, old.split(".")))' "$version"
gh api "$api/actions/runs/$run/attempts/$attempt" > "$tmp/run"
verify_run "$tmp/manifest" "$tmp/run"
test "$(docker buildx imagetools inspect "$registry_tag" | awk '/^Digest:/ {print $2}')" = "$expected"
bash scripts/check-index.sh "$ref"
docker pull "$ref"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$ref")" = "$built"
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
# Check workflow availability before publishing the stable catalog.
# On an idempotent retry main itself already contains those files.
pin=$(workflow_ref "$current" "$rev")
check_workflow_ref "$pin" "$rev"
test "$(gh api "$api/commits/main" --jq .sha)" = "$current"
test "$(docker buildx imagetools inspect "$registry_tag" | awk '/^Digest:/ {print $2}')" = "$expected"
check_workflow_ref "$pin" "$rev"
if [[ ${CHECK_ONLY:-false} == true ]]; then
  git push --atomic --dry-run origin "$rev:refs/heads/main" "$rev:$tag"
  echo "Проверено без публикации — $version, $rev, $ref" | tee -a "$GITHUB_STEP_SUMMARY"
  exit 0
fi
git push --atomic origin "$rev:refs/heads/main" "$rev:$tag"
test "$(gh api "$api/commits/main" --jq .sha)" = "$rev"
test "$(gh api "$api/commits/v$version" --jq .sha)" = "$rev"
gh api "$api/contents/$config?ref=main" --jq .content | base64 -d | cmp "$tmp/config" -
retire_workflow_refs "$base" || echo "::warning::Релиз опубликован. Проверьте временные ветки candidates/publish-*."
echo "Pulsar $version доступен в основном канале Home Assistant. Проверен образ $ref" | tee -a "$GITHUB_STEP_SUMMARY"
