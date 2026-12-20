#!/bin/bash
set -euo pipefail
git add -u
git add pulsar/config.yaml
git diff --cached --name-only | grep -Ev '^(README.md|pulsar/(README.md|DOCS.md|initial.yaml|next.md|config.yaml|CHANGELOG.md)|lite/(upstream|sources).json|THIRD_PARTY_NOTICES|requirements/(runtime-amd64|runtime-arm64|common).lock|voices/alisa/(manifest.json|SHA256SUMS)|runtime/(stress_fix_ru|units_ru|latin_ru).py)$' > unexpected || true
test ! -s unexpected
version=$(awk '/^version:/ {print $2}' pulsar/config.yaml | tr -d '"')
[[ $version =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]
git show HEAD:pulsar/config.yaml > previous.yaml
echo "arm_previous=true" >> "$GITHUB_OUTPUT"
old=$(awk '/^version:/ {print $2}' previous.yaml | tr -d '"')
echo "previous=$IMAGE:$old" >> "$GITHUB_OUTPUT"
echo "identity=Pulsar TTS" >> "$GITHUB_OUTPUT"
api="repos/$GITHUB_REPOSITORY"
gh api "$api/releases" --paginate --slurp | jq --arg tag "v$version" '[.[][] | select(.tag_name==$tag)]' > existing.json
if jq -e 'length > 0' existing.json >/dev/null; then
  if ! jq -e 'length==1 and .[0].draft and .[0].author.login=="github-actions[bot]"' existing.json >/dev/null; then
    echo "Версия $version уже занята." >> "$GITHUB_STEP_SUMMARY"
    exit 0
  fi
  old_rev=$(jq -r '.[0].target_commitish' existing.json)
  [[ $old_rev =~ ^[a-f0-9]{40}$ ]]
  if [[ $GITHUB_EVENT_NAME == schedule || ( $(gh api "$api/commits/$old_rev" --jq '.parents[].sha') == "$GITHUB_SHA" && ${REBUILD:-false} != true ) ]]; then
    echo "Уже есть черновик $version. Проверьте раздел Releases." >> "$GITHUB_STEP_SUMMARY"
    exit 0
  fi
  echo "draft=$(jq -r '.[0].id' existing.json)" >> "$GITHUB_OUTPUT"
  echo "old_rev=$old_rev" >> "$GITHUB_OUTPUT"
fi
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git commit -m "Prepare Pulsar TTS/STT $version"
gh auth setup-git
git push origin "HEAD:refs/heads/candidates/$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
echo "sha=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"
echo "version=$version" >> "$GITHUB_OUTPUT"
