#!/bin/bash
# One set of Supervisor permissions and data mappings for both channels.
set -euo pipefail
grep -Fxq 'name: Pulsar TTS/STT Dev' config.yaml
grep -Fxq 'slug: pulsar_tts_stt_dev' config.yaml
grep -Fxq 'boot: manual' config.yaml
grep -Fxq '  PULSAR_CHANNEL: dev' config.yaml
! grep -q '^image:' config.yaml || exit 1
sed -e 's/^name: Pulsar TTS\/STT Dev$/name: Pulsar TTS\/STT/' \
    -e 's/^slug: pulsar_tts_stt_dev$/slug: pulsar_tts_stt/' \
    -e 's/^boot: manual$/boot: auto/' \
    -e '/^environment:$/d' -e '/^  PULSAR_CHANNEL: dev$/d' config.yaml | sed '${/^$/d;}'
