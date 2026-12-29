#!/bin/bash
# Called in the selected main or beta source checkout. A candidate is always
# a direct child of the *current* main, even when extending a pending beta.
set -euo pipefail
: "${BASE_SHA:?required}" "${TARGET_VERSION:?required}" "${PREVIOUS_VERSION:?required}"
api="repos/$GITHUB_REPOSITORY"
test "$(gh api "$api/commits/main" --jq .sha)" = "$BASE_SHA"
source_revision=$(git rev-parse HEAD)
git add -u
for file in lite/debian-packages.json runtime/gigaam_catalog.json; do
  [[ ! -f $file ]] || git add "$file"
done
exclude=()
if git cat-file -e HEAD:pulsar/Dockerfile.source 2>/dev/null; then
  # Only the exact previously tracked recipe may be restored here.
  test "$(git rev-parse HEAD:pulsar/Dockerfile.source)" = "$(git rev-parse :pulsar/Dockerfile)"
  if git cat-file -e :pulsar/Dockerfile.source 2>/dev/null; then exit 1; fi
  exclude=(':(exclude)pulsar/Dockerfile' ':(exclude)pulsar/Dockerfile.source')
fi
grep -Fxq 'image: ghcr.io/vevsvevs/pulsar-tts-stt' pulsar/config.yaml
grep -Fxq "## $TARGET_VERSION" <(head -1 pulsar/CHANGELOG.md)
# Only scanner-owned tracked data and previously allowlisted source rules.
git diff --cached --no-renames --name-only -- . "${exclude[@]}" | grep -Ev '^(README.md|pulsar/(README.md|DOCS.md|initial.yaml|next.md|config.yaml|CHANGELOG.md)|lite/(upstream|sources|update_sources|debian-packages).json|lite/convert.lock|THIRD_PARTY_NOTICES|requirements/(runtime-amd64|runtime-arm64|common|build).lock|voices/alisa/(manifest.json|SHA256SUMS|user.txt)|runtime/(stress_fix_ru|units_ru|latin_ru|gigaam).py|runtime/(gigaam_catalog|gigaedge_models|ruaccent_models).json)$' > unexpected || true
if [[ -s unexpected ]]; then cat unexpected >&2; exit 1; fi
version=$(awk '/^version:/ {print $2}' pulsar/config.yaml | tr -d '"')
test "$version" = "$TARGET_VERSION"
python3 - "$version" "$PREVIOUS_VERSION" <<'PY'
import re,sys
def ver(v):
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+",v)
    return tuple(map(int,v.split(".")))
assert ver(sys.argv[1])>ver(sys.argv[2])
PY
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git fetch --no-tags origin main
test "$(git rev-parse origin/main)" = "$BASE_SHA"
git reset --soft "$BASE_SHA"
# Publish advances main to this exact tested commit, preserving its SHA.
git commit -m "Release $version" -m "Source: $source_revision"
gh auth setup-git
git push origin "HEAD:refs/heads/candidates/$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT-plan"
echo "sha=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"
echo "version=$version" >> "$GITHUB_OUTPUT"
