#!/bin/bash
# Keep sources independent. A previous image may supply only its three model directories.
set -euo pipefail
: "${MODEL_IMAGE:?}" "${GITHUB_OUTPUT:?}" "${ARCH:?}"
[[ "$MODEL_IMAGE" =~ ^ghcr\.io/vevsvevs/pulsar-tts-stt@sha256:[0-9a-f]{64}$ ]]
docker pull --platform "linux/$ARCH" "$MODEL_IMAGE"
docker image inspect "$MODEL_IMAGE" > previous-image.json
test "$(jq -r '.[0].Architecture' previous-image.json)" = "$ARCH"
hash_input() { sha256sum | cut -d' ' -f1; }
alisa=$(sha256sum voices/alisa/{manifest.json,SHA256SUMS} lite/install_voice.py | hash_input)
edge=$(jq -Sc '."ai-sage/GigaEdge-Models".files | with_entries(select(
  (.key | startswith("tts/")) and (.key | startswith("tts/model/text/") | not)))' runtime/gigaedge_models.json | hash_input)
stress=$( { sha256sum lite/{export.py,backend.py,convert.lock}
  grep -E '^(silero-stress|numpy|onnx|torch |onnxruntime)' requirements/{common,runtime-"$ARCH"}.lock
} | hash_input)
echo "args<<MODEL_ARGS" >> "$GITHUB_OUTPUT"
for family in alisa edge stress; do
  key=${!family}
  source=$family
  if [[ $(jq -r --arg label "io.pulsar.$family" '.[0].Config.Labels[$label]' previous-image.json) == "$key" ]]; then
    source=$MODEL_IMAGE
  fi
  echo "Model $family $key from $source"
  printf '%s_KEY=%s\n%s_SOURCE=%s\n' "${family^^}" "$key" "${family^^}" "$source" >> "$GITHUB_OUTPUT"
done
echo "MODEL_ARGS" >> "$GITHUB_OUTPUT"
