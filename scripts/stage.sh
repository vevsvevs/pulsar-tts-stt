#!/bin/bash
set -euo pipefail
case ${MODE:-full} in
  full|runtime)
    cmp tested/amd64/representations.json tested/arm64/representations.json
    cmp tested/amd64/stress.txt tested/arm64/stress.txt ;;
  ui) ;;
  *) exit 1 ;;
esac
cmp tested/amd64/changes.md tested/arm64/changes.md
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
trap 'docker logout ghcr.io' EXIT
refs=()
for arch in amd64 arm64; do
  digest=$(cat "tested/$arch/digest.txt")
  [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
  ref="$IMAGE@$digest"
  # Read the registry config by digest without fetching any model layers.
  docker buildx imagetools inspect "$ref" --format '{{json .Image}}' |
    jq -e --arg arch "$arch" --arg rev "$REV" --arg version "$VERSION" '
      .os=="linux" and .architecture==$arch and
      .config.Labels["org.opencontainers.image.revision"]==$rev and
      .config.Labels["org.opencontainers.image.version"]==$version' >/dev/null
  refs+=("$ref")
done
docker buildx imagetools create -t "$IMAGE:rc-$REV" "${refs[@]}"
docker logout ghcr.io
trap - EXIT
digest=$(docker buildx imagetools inspect "$IMAGE:rc-$REV" | awk '/^Digest:/ {print $2}')
[[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
bash scripts/check-index.sh "$IMAGE@$digest"
# Keep the mapping, not just the set of digests, in the final index.
docker buildx imagetools inspect --raw "$IMAGE@$digest" |
  jq -r '.manifests | sort_by(.platform.architecture)[].digest' |
  cmp - <(printf '%s\n' "${refs[@]#*@}")
echo "$IMAGE@$digest" > image.txt
{
  cat tested/amd64/changes.md
  printf '\n'
  if [[ ${MODE:-full} != ui ]]; then
    for arch in amd64 arm64; do
      sed "s/^| /| $arch · /" "tested/$arch/memory.md"
    done
  fi
} >> "$GITHUB_STEP_SUMMARY"
bash scripts/activate-dev.sh
