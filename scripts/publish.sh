#!/bin/bash
# Publish only the latest tested Dev snapshot. No rebuild or Git version tags.
set -euo pipefail
source scripts/release-state.sh
[[ $GITHUB_REPOSITORY == vevsvevs/pulsar-tts-stt && $GITHUB_REF == refs/heads/main &&
   $GITHUB_EVENT_NAME == workflow_dispatch && $GITHUB_ACTOR == "$GITHUB_REPOSITORY_OWNER" ]]
api="repos/$GITHUB_REPOSITORY"
version=$REQUESTED_VERSION
valid_version "$version"
main=$(git rev-parse origin/main)
dev=$(git rev-parse HEAD)
test "$main" = "$GITHUB_SHA"
check_heads "$main" "$dev"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export DOCKER_CONFIG="$tmp/docker"
mkdir "$DOCKER_CONFIG" "$tmp/catalog"
stable=$(git show "$main:pulsar/config.yaml" | app_version /dev/stdin)
if [[ $version == "$stable" ]]; then
  # The live catalog is authoritative for idempotent retries, even after
  # further development. Never retag an image or change a published number.
  ref=$(git show "$main:pulsar/Dockerfile" | pinned_image /dev/stdin)
  bash scripts/check-index.sh "$ref"
  echo "Версия $version уже в main. Образ $ref. Повторной публикации нет." >> "$GITHUB_STEP_SUMMARY"
  exit 0
fi
test "$(next_version "$stable" "$version")" = "$version"
test "$(app_version config.yaml)" = "$version"
if ! verify_candidate "$dev" "$version" "$tmp/manifest"; then
  echo '::error::Эта ревизия dev ещё не прошла проверку. Запустите Dev и проверьте результат в Home Assistant.'
  exit 1
fi
test "$(jq -er .base "$tmp/manifest")" = "$main"
test -z "$(git log --first-parent --format=%H --grep="^Release ${version//./[.]}$" "$main")"
built=$(jq -er .revision "$tmp/manifest")
image_revision=$built
if [[ $(jq -r .mode "$tmp/manifest") == docs ]]; then
  # The catalog changed, but the original, tested image must remain byte-identical.
  image_revision=$(jq -er .revision "$tmp/manifest.parent")
  previous_run=$(jq -er .run "$tmp/manifest.parent")
  previous_attempt=$(jq -er .attempt "$tmp/manifest.parent")
  gh api "$api/actions/runs/$previous_run/attempts/$previous_attempt" > "$tmp/original-run"
  verify_run "$tmp/manifest.parent" "$tmp/original-run"
fi
run=$(jq -er .run "$tmp/manifest")
attempt=$(jq -er .attempt "$tmp/manifest")
ref=$(jq -er .image "$tmp/manifest")
gh api "$api/actions/runs/$run/attempts/$attempt" > "$tmp/run"
verify_run "$tmp/manifest" "$tmp/run"
bash scripts/check-index.sh "$ref"
docker pull "$ref"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$ref")" = "$image_revision"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$ref")" = "$version"
docker run --rm --entrypoint python "$ref" -c '
import gigaam as g, model_store
for key in g.V4_PARTS:
    for name, _, size, _ in g.resources(g.CACHE, key):
        assert model_store.probe(g.model_base(key) + name, size) == size'
bash scripts/catalog.sh "$tmp/catalog"
# No Dev files, environment or repository history enter the stable tree.
tree=$(
  export GIT_INDEX_FILE="$tmp/index" GIT_DIR="$(git rev-parse --absolute-git-dir)"
  cd "$tmp/catalog"
  export GIT_WORK_TREE="$PWD"
  git read-tree --empty
  git add -f .
  git write-tree
)
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
release=$(git commit-tree "$tree" -p "$main" -m "Release $version" -m "Source: $built
Dev: $dev
Image: $ref")
gh auth setup-git
check_heads "$main" "$dev"
push=(--no-follow-tags --force-with-lease="refs/heads/main:$main" origin "$release:refs/heads/main")
git push --dry-run "${push[@]}"
# Reserve a numeric Docker tag only at final publication. Stable installs
# themselves use the identical content-addressed index.
tag="$image:$version"
inspect_tag() {
  docker buildx imagetools inspect "$tag" > "$tmp/tag" 2>"$tmp/error"
}
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
if inspect_tag; then
  test "$(awk '/^Digest:/ {print $2}' "$tmp/tag")" = "${ref#*@}" || {
    echo "::error::Тег образа $tag уже занят другой сборкой."
    exit 1
  }
else
  grep -Eiq 'manifest unknown|404|not found' "$tmp/error" || { cat "$tmp/error" >&2; exit 1; }
  if [[ ${CHECK_ONLY:-true} == false ]]; then
    check_heads "$main" "$dev"
    docker buildx imagetools create --prefer-index=false -t "$tag" "$ref"
  fi
fi
if [[ ${CHECK_ONLY:-true} != false ]]; then
  echo "Проверено без публикации — $version, $built, $ref" | tee -a "$GITHUB_STEP_SUMMARY"
  exit 0
fi
inspect_tag
test "$(awk '/^Digest:/ {print $2}' "$tmp/tag")" = "${ref#*@}"
check_heads "$main" "$dev"
git push "${push[@]}"
test "$(gh api "$api/commits/main" --jq .sha)" = "$release"
gh api "$api/contents/pulsar/config.yaml?ref=main" --jq .content | base64 -d | cmp "$tmp/catalog/pulsar/config.yaml" -
echo "Pulsar TTS/STT $version доступен в основном канале Home Assistant. Образ $ref" | tee -a "$GITHUB_STEP_SUMMARY"
