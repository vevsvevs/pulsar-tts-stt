#!/bin/bash
# HA installs 1.1.2 directly from the tested digest. Only development and
# candidate builds need the full recipe and the normal numeric image field.
set -euo pipefail
source scripts/release-state.sh
if [[ ! -e pulsar/Dockerfile.source ]]; then
  grep -Fxq 'image: ghcr.io/vevsvevs/pulsar-tts-stt' pulsar/config.yaml
  exit 0
fi
grep -Fxq 'version: "1.1.2"' pulsar/config.yaml
if grep -q '^image:' pulsar/config.yaml; then exit 1; fi
printf '# Pulsar stable image\nFROM %s\n' "$image112" | cmp - pulsar/Dockerfile
mv pulsar/Dockerfile.source pulsar/Dockerfile
echo 'image: ghcr.io/vevsvevs/pulsar-tts-stt' >> pulsar/config.yaml
# watch.py replaces numeric tags with TARGET_VERSION in the scanner step.
sed -i "s|$image112|ghcr.io/vevsvevs/pulsar-tts-stt:1.1.2|g" README.md
