#!/usr/bin/env bash
set -euo pipefail
kind=$1
tag=$2
image=ghcr.io/vevsvevs/pulsar-tts-stt@sha256:3de5f0e49a9ec08d18a965af31eb1d602e7bb040dddf38202a30d3a754dde1b3
mkdir -p results state
docker pull "$image"
test "$(docker image inspect "$image" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')" = c30a92879e46ec23789f8a4c4996597416b29fb1
args=()
if [[ "$tag" == candidate && "$kind" == python ]]; then
    for f in worker.py component_worker.py memory.py monitor.py monitor.html; do
        args+=(-v "$PWD/candidate/runtime/$f:/app/$f:ro")
    done
elif [[ "$tag" == candidate && "$kind" == native ]]; then
    for f in pulsar-gigaedge-tts pulsar-gigaedge-conversation; do
        args+=(-v "$PWD/candidate/build/gigaedge/$f:/usr/local/bin/$f:ro")
    done
fi
docker create --name verify-memory --init --memory=3g \
    -v "$PWD/experiments/memory:/lab:ro" -v "$PWD/experiments/validation:/validation:ro" \
    -v "$PWD/tests:/tests:ro" -v "$PWD/sdk/example/offline_assistant/virtual_house:/fixture:ro" \
    -v "$PWD/state:/data" -v "$PWD/results:/results" \
    -e PYTHONPATH=/app:/opt/stress:/tests:/lab:/validation -e TTS_THREADS=1 \
    "${args[@]}" --entrypoint sleep "$image" infinity
trap 'docker rm -f verify-memory >/dev/null || true' EXIT
docker start verify-memory
docker exec verify-memory python /lab/bench.py setup
docker network disconnect bridge verify-memory
docker exec verify-memory python /validation/verify.py "$kind" "$tag"
