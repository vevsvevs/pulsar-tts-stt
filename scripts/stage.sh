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
docker buildx imagetools create -t "$IMAGE:rc-$REV" "${refs[@]}"
docker logout ghcr.io
digest=$(docker buildx imagetools inspect "$IMAGE:rc-$REV" | awk '/^Digest:/ {print $2}')
[[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
bash scripts/check-index.sh "$IMAGE@$digest"
docker buildx imagetools inspect --raw "$IMAGE@$digest" | jq -r '.manifests[].digest' | sort > actual
printf '%s\n' "${refs[@]#*@}" | sort | cmp actual -
echo "$IMAGE@$digest" > image.txt
cat release/changes.md >> "$GITHUB_STEP_SUMMARY"
printf '\n' >> "$GITHUB_STEP_SUMMARY"
cat release/memory.md >> "$GITHUB_STEP_SUMMARY"
bash scripts/activate-dev.sh
