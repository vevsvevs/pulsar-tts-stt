#!/bin/bash
set -euo pipefail
mkdir -p release
cmp tested/amd64/representations.json tested/arm64/representations.json
cmp tested/amd64/stress.txt tested/arm64/stress.txt
cmp tested/amd64/changes.md tested/arm64/changes.md
cp tested/amd64/changes.md release/
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
refs=()
for arch in amd64 arm64; do
  docker load -i "tested/$arch/image.tar"
  src="$IMAGE:$VERSION"
  test "$(docker inspect --format '{{.Architecture}}' "$src")" = "$arch"
  test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$src")" = "$REV"
  test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$src")" = "$VERSION"
  tag="$IMAGE:rc-$REV-$arch"
  docker tag "$src" "$tag"
  for attempt in 1 2 3; do
    if docker push "$tag" 2>push.err | tee pushed; then
      cat push.err >&2
      break
    fi
    cat push.err >&2
    if (( attempt == 3 )) || ! grep -Eiq 'unknown blob|blob unknown|timeout|timed out|connection (reset|refused)|unexpected EOF|too many requests|429|5[0-9]{2} (Bad Gateway|Service Unavailable|Gateway Timeout|Internal Server Error)' push.err pushed; then
      exit 1
    fi
    echo "::warning::Не удалось отправить образ $arch. Повтор через $((attempt * 15)) с."
    sleep "$((attempt * 15))"
  done
  digest=$(awk '/digest: sha256:/ {print $3}' pushed)
  [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
  refs+=("$IMAGE@$digest")
  docker image rm "$src"
  sed "s/^| /| $arch · /" "tested/$arch/memory.md" >> release/memory.md
done
touch -t 200001010000 tested/amd64/audio/*.wav
zip -X -j release/Audio.zip tested/amd64/audio/{lite,resample48,gigaedge-female-native,gigaedge-female-resample48,gigaedge-male-native,gigaedge-male-resample48}-0.wav
docker buildx imagetools create -t "$IMAGE:rc-$REV" "${refs[@]}"
docker logout ghcr.io
digest=$(docker buildx imagetools inspect "$IMAGE:rc-$REV" | awk '/^Digest:/ {print $2}')
[[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
bash scripts/check-index.sh "$IMAGE@$digest"
docker buildx imagetools inspect --raw "$IMAGE@$digest" | jq -r '.manifests[].digest' | sort > actual
printf '%s\n' "${refs[@]#*@}" | sort | cmp actual -
echo "$IMAGE@$digest" > image.txt
python3 -c 'from pathlib import Path; print(Path("release/changes.md").read_text().split("\n",1)[1].strip())' > notes
cat release/memory.md >> "$GITHUB_STEP_SUMMARY"
bash scripts/beta.sh
api="repos/$GITHUB_REPOSITORY"
test "$(gh api "$api/commits/main" --jq .sha)" = "$GITHUB_SHA"
if [[ -n ${DRAFT_ID:-} ]]; then
  [[ $DRAFT_ID =~ ^[0-9]+$ ]]
  endpoint="$api/releases/$DRAFT_ID"
  gh api "$endpoint" | jq -e --arg old "$OLD_REV" --arg rev "$REV" --arg tag "v$VERSION" '
    .draft and (.target_commitish==$old or .target_commitish==$rev)
    and .tag_name==$tag and .author.login=="github-actions[bot]"'
  gh release upload "v$VERSION" --clobber release/Audio.zip
  # GitHub can reset a draft to untagged-* when PATCH omits tag_name.
  gh api -X PATCH "$endpoint" -f tag_name="v$VERSION" -f name="Pulsar TTS/STT $VERSION" \
    -f target_commitish="$REV" -F body=@notes -F draft=true |
    jq -er --arg rev "$REV" --arg tag "v$VERSION" '
      select(.draft and .target_commitish==$rev and .tag_name==$tag) | .html_url'
else
  gh release create "v$VERSION" --draft --target "$REV" --title "Pulsar TTS/STT $VERSION" --notes-file notes release/Audio.zip
fi
mkdir verify
gh release download "v$VERSION" -D verify -p Audio.zip
cmp release/Audio.zip verify/Audio.zip
gh api "$api/releases?per_page=100" --paginate --slurp |
  jq -e --arg rev "$REV" --arg tag "v$VERSION" --rawfile notes notes '
    [.[][]|select(.tag_name==$tag)] | length==1 and
    (.[0] | .draft and (.prerelease|not) and .target_commitish==$rev and
     (.body|gsub("\r";"")|rtrimstr("\n"))==($notes|rtrimstr("\n")) and
     [.assets[].name]==["Audio.zip"])'
echo "Draft source, notes and assets verified"
if ! docker manifest inspect "$IMAGE@$digest" >/dev/null; then
  echo "::warning::Сделайте пакет pulsar-tts-stt публичным в настройках GHCR до публикации черновика."
fi
