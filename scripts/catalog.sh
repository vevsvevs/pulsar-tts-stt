#!/bin/bash
set -euo pipefail
api="repos/$GITHUB_REPOSITORY"
beta=$1
app=channel/pulsar_tts_stt_beta
mkdir -p "$app"
# A one-off diagnostic catalog may pin an image by digest. When we return
# to a numbered registry tag, remove only that generated one-line wrapper.
if [[ -f $app/Dockerfile ]] && grep -Fxq '# Pulsar diagnostic image' "$app/Dockerfile"; then
  rm "$app/Dockerfile"
fi
rm -f "$app/translations/en.yaml"
cp LICENSE channel/
gh api "$api/contents/THIRD_PARTY_NOTICES?ref=$REV" --jq .content | base64 -d > channel/THIRD_PARTY_NOTICES
test -s channel/THIRD_PARTY_NOTICES
cp -r pulsar/icon.png pulsar/translations "$app/"
gh api "$api/contents/pulsar/config.yaml?ref=$REV" --jq .content | base64 -d > stable.yaml
grep -Fx "version: \"$VERSION\"" stable.yaml
grep -Fx 'arch: [amd64, aarch64]' stable.yaml
sed -e 's|^name: Pulsar TTS/STT$|name: Pulsar TTS/STT Beta|' \
    -e 's/^slug: pulsar_tts_stt$/slug: pulsar_tts_stt_beta/' \
    -e "s/^version:.*/version: \"$beta\"/" -e 's/^boot: auto$/boot: manual/' stable.yaml > "$app/config.yaml"
printf '\nenvironment:\n  PULSAR_CHANNEL: beta\n' >> "$app/config.yaml"
grep -Fx 'slug: pulsar_tts_stt_beta' "$app/config.yaml"
grep -Fx 'name: Pulsar TTS/STT Beta' "$app/config.yaml"
grep -Fx "image: $IMAGE" "$app/config.yaml"
sed 's|^name: Pulsar TTS/STT$|name: Pulsar TTS/STT Beta|' repository.yaml > channel/repository.yaml
cp pulsar/README.md "$app/README.md"
cp pulsar/README.md channel/README.md
cp pulsar/DOCS.md "$app/DOCS.md"
sed "1c## $beta" release/changes.md > "$app/CHANGELOG.md"
jq -n --arg beta "$beta" --arg revision "$REV" --arg image "$(cat image.txt)" \
  --arg base "$BASE" --arg run "$GITHUB_RUN_ID" --arg attempt "$GITHUB_RUN_ATTEMPT" --arg head "$GITHUB_SHA" \
  '{beta:$beta,revision:$revision,image:$image,base:$base,run:$run,attempt:$attempt,run_head:$head}' > channel/beta.json
echo "[Исходный код](https://github.com/$GITHUB_REPOSITORY/tree/$REV)" >> channel/README.md
