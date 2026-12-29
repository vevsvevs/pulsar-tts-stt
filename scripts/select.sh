#!/bin/bash
set -euo pipefail
api="repos/$GITHUB_REPOSITORY"
base=$(git rev-parse HEAD)
stable=$(awk '/^version:/ {print $2}' pulsar/config.yaml | tr -d '"')
catalog=$(git rev-parse refs/remotes/origin/beta)
git show "$catalog:beta.json" > beta.json
model_image=$(jq -er '.image | select(test("^ghcr[.]io/vevsvevs/pulsar-tts-stt@sha256:[0-9a-f]{64}$"))' beta.json)
beta=$(jq -er .revision beta.json)
source scripts/release-state.sh
beta_version=$(catalog_counter beta.json "$catalog")
[[ $beta =~ ^[0-9a-f]{40}$ && $beta_version =~ ^[0-9]+\.[0-9]+\.[0-9]+(-rc\.[1-9][0-9]*)?$ ]]
app_version=$(catalog_version beta.json)
previous=$(stable_image "$stable" "$IMAGE")
pending=false
if [[ -f .github/approved-1.1.2 ]]; then
  # Continue scheduled scans while the owner is reviewing this release.
  # Do not replace the catalog under their feet or fork from old 1.1.1.
  [[ $catalog == "$catalog112" && $stable == 1.1.1 ]]
  pending=true
  source=$(git rev-parse refs/remotes/origin/candidates/promote-1.1.2-final)
  approved_112 "$base" "$source" approved.json
  scan=true; force=false
  if [[ $GITHUB_EVENT_NAME == push || ${PATCH:-false} == true ]]; then
    echo "::error::Сначала завершите Publish 1.1.2. Кандидат защищён от замены."
    exit 1
  fi
  echo "До публикации 1.1.2 изменения будут показаны только в отчёте." >> "$GITHUB_STEP_SUMMARY"
elif [[ "$GITHUB_EVENT_NAME" == push ]]; then
  [[ "$GITHUB_REF" == refs/heads/candidates/manual-* ]]
  test "$(gh api "$api/commits/$GITHUB_REF_NAME" --jq .sha)" = "$GITHUB_SHA"
  source=$GITHUB_SHA
  scan=false
  force=true
else
  [[ "$GITHUB_REF" == refs/heads/main ]]
  source=$base; scan=true; force=${PATCH:-false}
  if python3 - "$stable" "${app_version%-rc.*}" <<'PYV'
import sys
raise SystemExit(0 if tuple(map(int,sys.argv[2].split(".")))>tuple(map(int,sys.argv[1].split("."))) else 1)
PYV
  then
    source=$beta
  fi
fi
if [[ "$source" != "$base" ]]; then
  # A work branch can contain review fixes. The plan is always
  # squashed onto main and the final commit must have that sole parent.
  if [[ "$GITHUB_EVENT_NAME" == push ]]; then
    test "$(gh api "$api/compare/$base...$source?per_page=1" --jq .merge_base_commit.sha)" = "$base"
  else
    test "$(git show -s --format=%P "$source")" = "$base"
  fi
  git show "$source:pulsar/config.yaml" > selected.yaml
  version=$(awk '/^version:/ {print $2}' selected.yaml | tr -d '"')
else
  version=$stable
  test -f lite/update_sources.json
fi
version=$(next_beta_version "$stable" "$beta_version" "$version")
printf 'base=%s\nsource=%s\nbeta=%s\nversion=%s\nstable=%s\nprevious=%s\nidentity=Pulsar TTS\nscan=%s\nforce=%s\n' "$base" "$source" "$beta" "$version" "$stable" "$previous" "$scan" "$force" >> "$GITHUB_OUTPUT"
printf 'catalog=%s\nmodel_image=%s\npending=%s\n' "$catalog" "$model_image" "$pending" >> "$GITHUB_OUTPUT"
echo "Stable $stable; beta $app_version; candidate $version ($source)" >> "$GITHUB_STEP_SUMMARY"
