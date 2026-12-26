#!/bin/bash
set -euo pipefail
: "${ARCH:?}" "${EXPORT_PLAN:?}"
python3.12 -m venv .verify-venv
source .verify-venv/bin/activate
grep -E '^(flatbuffers|packaging|typing-extensions|onnx-asr)==' requirements/common.lock > verify.lock
grep -E '^(numpy|onnxruntime|protobuf|regex)==' requirements/runtime-${ARCH}.lock >> verify.lock
pip install --require-hashes --no-deps -r verify.lock
rev=$(jq -er .gigaam.revision lite/update_sources.json)
wrapper=$(jq -er .gigaam.wrapper_revision lite/update_sources.json)
while read -r generation; do
  python tools/verify_gigaam_export.py "exported/v$generation" exported/corpus/cases.json --generation "$generation" \
    --gigaam-revision "$rev" --wrapper-revision "$wrapper"
done < <(jq -er '.[]' <<< "$EXPORT_PLAN")
