#!/bin/bash
set -euo pipefail
source scripts/release-state.sh
summary() {
  echo "$1" | tee -a "$GITHUB_STEP_SUMMARY"
}
trap 'echo "::error::Сбой публикации на строке $LINENO"; echo "Публикация не завершена. Проверьте журнал и повторите Publish." >> "$GITHUB_STEP_SUMMARY"' ERR
[[ $GITHUB_REPOSITORY == vevsvevs/pulsar-tts-stt ]]
api="repos/$GITHUB_REPOSITORY"
image=ghcr.io/vevsvevs/pulsar-tts-stt
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export DOCKER_CONFIG="$tmp/docker"
mkdir "$DOCKER_CONFIG"
config=pulsar/config.yaml
current=$(awk '/^version:/ {print $2}' "$config" | tr -d '"')
[[ $current =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]
summary "Событие $GITHUB_EVENT_NAME ${ACTION:-} · версия в магазине $current"
case "$GITHUB_EVENT_NAME" in
  release) [[ $GITHUB_REF == "refs/tags/$TAG" ]] ;;
  workflow_dispatch) [[ $GITHUB_REF == refs/heads/main ]] ;;
  schedule|push)
    [[ $GITHUB_REF == refs/heads/main ]]
    TAG=$(gh api "$api/releases" --paginate --slurp | jq -r '
      [.[][] | select(.draft==false and .prerelease==false and .published_at!=null)
       | select(.tag_name | test("^v[0-9]+[.][0-9]+([.][0-9]+)?$"))]
      | max_by(.published_at) | .tag_name // empty')
    if [[ -z $TAG ]]; then summary "Стабильных выпусков пока нет."; exit 0; fi ;;
  *) exit 1 ;;
esac
if [[ $TAG =~ ^v[0-9.]+-rc\.[0-9]+$ ]]; then
  summary "Бета обслуживается процессом Candidate. Стабильный канал не изменён."
  exit 0
fi
[[ $TAG =~ ^v[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]
version=${TAG#v}
metadata="$tmp/release.json"
gh api "$api/releases/tags/$TAG" > "$metadata"
state=$(release_state "$metadata" "$current" "$TAG")
summary "GitHub $TAG · $state"
case "$state" in
  draft|prerelease) summary "Выпуск предварительный. В магазине сохранена стабильная версия."; exit 0 ;;
  older) summary "Автоматический откат запрещён."; exit 0 ;;
  installed)
    if [[ $GITHUB_EVENT_NAME == schedule ]]; then
      summary "Магазин уже обновлён."; exit 0
    fi ;;
  promote) ;;
  *) exit 1 ;;
esac
rev=$(gh api "$api/commits/$TAG" --jq .sha)
base=$(git rev-parse HEAD)
if [[ $state == promote ]]; then
  test "$(gh api "$api/commits/$rev" --jq '.parents[].sha')" = "$base" || {
    echo "::error::main изменился. Нужен свежий кандидат."; exit 1;
  }
fi
gh api "$api/contents/$config?ref=$rev" --jq .content | base64 -d > "$tmp/config"
grep -Fx "version: \"$version\"" "$tmp/config"
grep -Fx "image: $image" "$tmp/config"
if grep -Fq aarch64 "$tmp/config"; then multi=true; else multi=false; fi
if [[ $state == installed ]]; then cmp "$config" "$tmp/config"; fi
gh release download "$TAG" -p image.txt -D "$tmp"
ref=$(cat "$tmp/image.txt")
[[ $ref =~ ^ghcr\.io/vevsvevs/pulsar-tts-stt@sha256:[a-f0-9]{64}$ ]]
if [[ $multi == true ]]; then bash scripts/check-index.sh "$ref"; fi
if [[ $state == promote ]] || jq -e 'any(.assets[]; .name=="beta.json")' "$metadata" >/dev/null; then
  gh release download "$TAG" -p beta.json -D "$tmp"
  beta=$(jq -er --arg rev "$rev" --arg image "$ref" 'select(.revision==$rev and .image==$image)|.beta' "$tmp/beta.json")
  [[ $beta == "$version"-rc.* && $beta =~ ^[0-9.]+-rc\.[0-9]+$ ]]
  gh api "$api/releases/tags/v$beta" | jq -e '.prerelease and (.draft|not)'
  gh api "$api/contents/beta.json?ref=v$beta" --jq .content | base64 -d | cmp "$tmp/beta.json" -
  test "$(docker buildx imagetools inspect "$image:$beta" | awk '/^Digest:/ {print $2}')" = "${ref#*@}"
  summary "Подтверждён образ беты $beta"
fi
docker pull "$ref" || { echo "::error::Проверьте публичность GHCR и повторите задание."; exit 1; }
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$ref")" = "$rev"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$ref")" = "$version"
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
digest() { docker buildx imagetools inspect "$1" | awk '/^Digest:/ {print $2}'; }
if ! docker manifest inspect "$image:$version" >/dev/null 2>&1; then
  test "$(digest "$image:rc-$rev")" = "${ref#*@}"
  docker buildx imagetools create --prefer-index=false -t "$image:$version" "$ref"
fi
docker logout ghcr.io
test "$(digest "$image:$version")" = "${ref#*@}"
docker pull "$image:$version"
if [[ $state == promote ]]; then
  gh api "$api/releases/tags/$TAG" | jq -e '.draft==false and .prerelease==false'
  test "$(gh api "$api/commits/$TAG" --jq .sha)" = "$rev"
  gh api -X PATCH "$api/git/refs/heads/main" -f sha="$rev" -F force=false --jq .object.sha
fi
gh api "$api/contents/$config?ref=main" --jq .content | base64 -d | cmp "$tmp/config" -
summary "Pulsar TTS/STT $version доступен в HAOS. Проверены публичный образ $ref и конфигурация main."
echo "verified=$version" >> "$GITHUB_OUTPUT"
