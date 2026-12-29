#!/bin/bash
set -euo pipefail
source scripts/release-state.sh
test "$(git rev-parse HEAD)" = "$SOURCE"
check_heads "$BASE_SHA" "$SOURCE"
version=$(app_version config.yaml)
test "$version" = "$TARGET_VERSION"
test "$(next_version "$PREVIOUS_VERSION" "$version")" = "$version"
grep -Fxq "## $version" <(head -1 CHANGELOG.md)
git add -u
for file in lite/debian-packages.json runtime/gigaam_catalog.json; do
  [[ ! -f $file ]] || git add "$file"
done
# Only the scanner's generated files may differ from the selected dev commit.
git diff --cached --no-renames --name-only -- . | grep -Ev '^(config.yaml|CHANGELOG.md|pulsar/(repository.md|next.md)|lite/(upstream|sources|update_sources|debian-packages).json|lite/convert.lock|THIRD_PARTY_NOTICES|requirements/(runtime-amd64|runtime-arm64|common|build).lock|voices/alisa/(manifest.json|SHA256SUMS|user.txt)|runtime/(stress_fix_ru|units_ru|latin_ru|gigaam).py|runtime/(gigaam_catalog|gigaedge_models|ruaccent_models).json)$' > unexpected || true
if [[ -s unexpected ]]; then cat unexpected >&2; exit 1; fi
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git commit --allow-empty -m "Test Dev $version" -m "Source: $SOURCE"
git bundle create "$RUNNER_TEMP/plan.bundle" HEAD "^$SOURCE"
echo "sha=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"
echo "version=$version" >> "$GITHUB_OUTPUT"
