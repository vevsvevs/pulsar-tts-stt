#!/bin/bash
set -euo pipefail
case $MODE in docs|full|runtime|ui) ;; *) exit 1 ;; esac
: "${SUITES:?Missing test plan}"
[[ $SUITES != none ]]
voices=0
for arch in amd64 arm64; do
  actual=$(cat "tested/$arch/suites.txt")
  # Only an expanded suite (installed system packages changed) may differ.
  [[ $actual == "$SUITES" || ( $MODE == full && $actual == all ) ]]
  if [[ $actual == all || ,$actual, == *,alisa,* ]]; then
    for file in representations.json stress.txt memory.md; do
      test -s "tested/$arch/$file"
    done
    ((++voices))
  fi
done
if (( voices == 2 )); then
  cmp tested/amd64/representations.json tested/arm64/representations.json
  cmp tested/amd64/stress.txt tested/arm64/stress.txt
fi
cmp tested/amd64/changes.md tested/arm64/changes.md
if [[ $MODE == docs ]]; then exec bash scripts/reuse-catalog.sh; fi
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
  for arch in amd64 arm64; do
    if [[ -s tested/$arch/memory.md ]]; then
      sed "s/^| /| $arch · /" "tested/$arch/memory.md"
    fi
  done
} >> "$GITHUB_STEP_SUMMARY"
bash scripts/activate-dev.sh
