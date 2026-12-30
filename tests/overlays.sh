#!/bin/bash
# Read-only registry integration test for changes to our build machinery.
# The files modified below exist only in the temporary checkout.
set -euo pipefail
export IMAGE=ghcr.io/vevsvevs/pulsar-tts-stt
export PARENT_IMAGE PARENT_REVISION VERSION REV
PARENT_IMAGE=$(jq -er .image dev.json)
if [[ $(jq -r .mode dev.json) == docs ]]; then
  origin=$(jq -er .origin dev.json)
  [[ $origin =~ ^[0-9a-f]{40}$ ]]
  PARENT_REVISION=$(git show "$origin:dev.json" | jq -er .revision)
else
  PARENT_REVISION=$(jq -er .revision dev.json)
fi
VERSION=$(jq -er .version dev.json)
REV=$(git rev-parse HEAD)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git archive HEAD | tar -xf - -C "$tmp"
cd "$tmp"
bash scripts/check-index.sh "$PARENT_IMAGE"
# Exercise the exact metadata path used during activation, without pushing.
docker buildx imagetools inspect --raw "$PARENT_IMAGE" |
  jq -r '.manifests[].digest' | while read -r digest; do
    docker buildx imagetools inspect "$IMAGE@$digest" --format '{{json .Image}}' |
      jq -e --arg rev "$PARENT_REVISION" --arg v "$VERSION" '
        .os=="linux" and .config.Labels["org.opencontainers.image.revision"]==$rev and
        .config.Labels["org.opencontainers.image.version"]==$v'
  done
echo '<!-- UI check -->' >> runtime/monitor.html
MODE=ui bash scripts/build-overlay.sh
bash scripts/test-pages.sh "$IMAGE:$VERSION"
echo '# Runtime check' >> runtime/monitor.py
echo '<!-- UI and runtime check -->' >> runtime/settings.html
MODE=runtime bash scripts/build-overlay.sh
bash scripts/test-pages.sh "$IMAGE:$VERSION"
docker run --rm --network none --entrypoint cat "$IMAGE:$VERSION" /app/monitor.py | cmp - runtime/monitor.py
sed "s|^FROM .*|FROM $IMAGE:$VERSION|" Dockerfile > "$tmp/dev.Dockerfile"
docker buildx build --builder default --pull=false --load -t pulsar-dev:check -f "$tmp/dev.Dockerfile" .
bash scripts/test-pages.sh pulsar-dev:check
