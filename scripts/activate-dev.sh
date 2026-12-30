#!/bin/bash
# Keep the owner’s local Rebuild workflow. Change only the base digest and
# record what was tested. Never advance dev over a concurrent edit.
set -euo pipefail
source scripts/release-state.sh
test "$(git rev-parse HEAD)" = "$REV"
test "$(git show -s --format=%P HEAD)" = "$SOURCE"
test "$(app_version config.yaml)" = "$VERSION"
test "$GITHUB_SHA" = "$BASE"
check_heads "$BASE" "$SOURCE"
ref=$(cat image.txt)
[[ $ref == "$image"@sha256:* && ${ref#*@sha256:} =~ ^[a-f0-9]{64}$ ]]
sed -i "s|^FROM .*|FROM $ref|" Dockerfile
test "$(pinned_image Dockerfile)" = "$ref"
jq -n --arg version "$VERSION" --arg revision "$REV" --arg image "$ref" \
      --arg source "$SOURCE" --arg base "$BASE" --arg run "$GITHUB_RUN_ID" --arg attempt "$GITHUB_RUN_ATTEMPT" \
      --arg mode "${MODE:-full}" --arg origin "${ORIGIN:-}" \
      '{version:$version,revision:$revision,image:$image,source:$source,base:$base,run:$run,attempt:$attempt,mode:$mode}
       + (if $mode=="full" then {} else {origin:$origin} end)' > dev.json
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add Dockerfile dev.json
git commit -m "Dev $VERSION"
head=$(git rev-parse HEAD)
verify_candidate "$head" "$VERSION" verified.json
check_heads "$BASE" "$SOURCE"
gh auth setup-git
git push --no-follow-tags --force-with-lease="refs/heads/dev:$SOURCE" origin "$head:refs/heads/dev"
check_heads "$BASE" "$head"
echo "Dev $VERSION прошла испытания. Обновите магазин и пересоберите приложение, если номер не изменился. Коммит $head, образ $ref" >> "$GITHUB_STEP_SUMMARY"
