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
repo=$PWD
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
# A UI-only build keeps the parent server. Use the matching pages and routes
# even when the changes under test introduce a new HTTP contract.
git -C "$repo" archive "$PARENT_REVISION" runtime/{settings,monitor}.html | tar -xf -
routes=()
if grep -Fq '<a href="./">Настройки</a>' runtime/monitor.html; then
  routes=(--settings-at-root)
fi
echo '<!-- UI check -->' >> runtime/monitor.html
MODE=ui bash scripts/build-overlay.sh
bash scripts/test-pages.sh "$IMAGE:$VERSION" "${routes[@]}"
git -C "$repo" archive HEAD runtime/{settings,monitor}.html | tar -xf -
echo '# Runtime check' >> runtime/monitor.py
echo '<!-- UI and runtime check -->' >> runtime/settings.html
MODE=runtime bash scripts/build-overlay.sh
bash scripts/test-pages.sh "$IMAGE:$VERSION"
docker run --rm --network none --entrypoint cat "$IMAGE:$VERSION" /app/monitor.py | cmp - runtime/monitor.py
# Test the Supervisor sources directly on the pinned base, with no synthetic
# runtime layer between that image and the code used by the startup probes.
git -C "$repo" archive HEAD runtime/monitor.py runtime/settings.html | tar -xf -
grep -Fxq "FROM $PARENT_IMAGE" Dockerfile
sed 's|^FROM .*|FROM pulsar-base:verified|' Dockerfile > "$tmp/dev.Dockerfile"
docker buildx build --builder default --pull=false --load -t pulsar-dev:check -f "$tmp/dev.Dockerfile" .
bash scripts/test-pages.sh pulsar-dev:check
docker run --rm --network none --entrypoint cat pulsar-dev:check /app/.dev-revision
for suite in gateway stt_preload voice_routing integrated_agent; do
  docker run --init --rm --network none -v "$PWD/tests:/tests:ro" --entrypoint python pulsar-dev:check "/tests/test_$suite.py"
done
docker run --init --rm --network none --memory=3g --tmpfs /data -e PULSAR_TEST_DISPOSABLE=1 \
  -v "$PWD/tests:/tests:ro" --entrypoint python pulsar-dev:check /tests/test_startup_native.py
# Check both timer transitions with an existing packing preference.
# Use the same pinned files and checksum checks as the app, then run offline.
if ! git -C "$repo" diff --quiet "$REV^" "$REV" -- tests/test_process_retention_native.py tests/test_stt_preload.py; then
  PYTHONPATH=runtime timeout 120 python3 -c 'from pathlib import Path
import gigaam
gigaam.prepare("v4_rnnt", True, root=Path("test-gigaam"))'
  docker run --init --rm --network none --memory=3g -e 'CHECK_MODEL=GigaAM v4 RNN-T' \
    -v "$PWD/test-gigaam:/data/gigaam:ro" -v "$PWD/tests:/tests:ro" \
    --entrypoint python pulsar-dev:check /tests/test_process_retention_native.py --check-stt-timer
fi
bash scripts/boot.sh pulsar-dev:check dev
if command -v google-chrome >/dev/null; then
  python3 tests/test_monitor_layout.py
fi
