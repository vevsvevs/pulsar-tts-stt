#!/bin/bash
# Generate a clean, self-contained stable catalog in an empty directory.
set -euo pipefail
source scripts/release-state.sh
out=${1:?empty directory}
version=$(app_version config.yaml)
ref=$(pinned_image Dockerfile)
test -d "$out" && test -z "$(ls -A "$out")" || exit 1
mkdir -p "$out/pulsar" "$out/.github/workflows"
cp LICENSE THIRD_PARTY_NOTICES "$out/"
cp pulsar/repository.md "$out/README.md"
sed 's/^name: Pulsar TTS\/STT Dev$/name: Pulsar TTS\/STT/' repository.yaml > "$out/repository.yaml"
cp -r icon.png translations DOCS.md CHANGELOG.md pulsar/README.md "$out/pulsar/"
bash scripts/stable-config.sh > "$out/pulsar/config.yaml"
printf '# Pulsar TTS/STT stable image\nFROM %s\n' "$ref" > "$out/pulsar/Dockerfile"
cp .github/workflows/{publish,updates}.yml "$out/.github/workflows/"
grep -Fxq 'slug: pulsar_tts_stt' "$out/pulsar/config.yaml"
grep -Fxq 'name: Pulsar TTS/STT' "$out/repository.yaml"
grep -Fxq "## $version" <(head -1 "$out/pulsar/CHANGELOG.md")
grep -Fq "$image:$version" "$out/README.md"
