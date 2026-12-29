#!/bin/bash
# The scheduled and manual entry point lives on main, sources live in dev.
set -euo pipefail
source scripts/release-state.sh
[[ $GITHUB_REF == refs/heads/main && $GITHUB_SHA == "$(git rev-parse origin/main)" ]]
base=$GITHUB_SHA
source=$(git rev-parse HEAD)
check_heads "$base" "$source"
stable=$(git show "$base:pulsar/config.yaml" | app_version /dev/stdin)
version=$(next_version "$stable" "$(app_version config.yaml)")
previous=$(git show "$base:pulsar/Dockerfile" | pinned_image /dev/stdin)
model_image=$(pinned_image Dockerfile)
scan=true; force=false
if [[ $GITHUB_EVENT_NAME == workflow_dispatch && ${SCOPE:-pinned} == pinned ]]; then
  scan=false; force=true
fi
printf 'base=%s\nsource=%s\nversion=%s\nstable=%s\nprevious=%s\nmodel_image=%s\nscan=%s\nforce=%s\n' \
  "$base" "$source" "$version" "$stable" "$previous" "$model_image" "$scan" "$force" >> "$GITHUB_OUTPUT"
echo "Стабильная версия $stable, Dev $version ($source)" >> "$GITHUB_STEP_SUMMARY"
