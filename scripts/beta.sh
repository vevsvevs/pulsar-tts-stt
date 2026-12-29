#!/bin/bash
# Called after both architectures have passed the candidate checks.
set -euo pipefail
source scripts/release-state.sh
api="repos/$GITHUB_REPOSITORY"
test "$(gh api "$api/commits/main" --jq .sha)" = "$BASE"
test "$(gh api "$api/commits/$REV" --jq '.parents[].sha')" = "$BASE"
gh auth setup-git
url="https://github.com/$GITHUB_REPOSITORY.git"
git init -q -b beta channel
git -C channel remote add origin "$url"
git -C channel config user.name "github-actions[bot]"
git -C channel config user.email "41898282+github-actions[bot]@users.noreply.github.com"
if [[ -n $(git ls-remote --heads "$url" refs/heads/beta) ]]; then
  git -C channel fetch -q --depth=1 origin beta
  git -C channel reset --hard FETCH_HEAD
  test -s channel/beta.json
  previous_rev=$(jq -er .revision channel/beta.json)
  if [[ $previous_rev != "$REV" ]]; then
    test "$previous_rev" = "$EXPECTED_BETA"
    test "$(git -C channel rev-parse HEAD)" = "$EXPECTED_CATALOG"
  fi
fi
if [[ -f channel/beta.json && $(jq -r .revision channel/beta.json) == "$REV" ]]; then
  beta=$(jq -r .beta channel/beta.json)
  test "$(jq -r .image channel/beta.json)" = "$(cat image.txt)"
else
  beta=$VERSION
  if [[ -s channel/beta.json ]]; then
    previous=$(catalog_counter channel/beta.json "$EXPECTED_CATALOG")
    stable=$(gh api "$api/contents/pulsar/config.yaml?ref=$BASE" --jq .content | base64 -d | awk '/^version:/ {print $2}' | tr -d '"')
    test "$(next_beta_version "$stable" "$previous" "$VERSION")" = "$VERSION"
  fi
  bash scripts/catalog.sh "$beta"
  git -C channel add .
  git -C channel fetch -q --no-tags --depth=1 origin "$REV"
  tree=$(git -C channel write-tree)
  next=$(git -C channel commit-tree "$tree" -p HEAD -p "$REV" -m "Pulsar TTS/STT Beta $beta")
  git -C channel update-ref refs/heads/beta "$next"
fi
[[ $beta == "$VERSION" && $beta =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
pin_workflows "$BASE" "$REV"
ref=$(cat image.txt)
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
# Supervisor pulls the numeric tag. Publish will verify this same digest.
# A registry error is not proof that the tag is free.
if docker buildx imagetools inspect "$IMAGE:$beta" > beta-tag 2>beta-tag.err; then
  test "$(awk '/^Digest:/ {print $2}' beta-tag)" = "${ref#*@}" || {
    echo "::error::Тег $beta уже занят другим образом."
    exit 1
  }
else
  grep -Eiq 'not found|manifest unknown|404' beta-tag.err || { cat beta-tag.err >&2; exit 1; }
  docker buildx imagetools create --prefer-index=false -t "$IMAGE:$beta" "$ref"
fi
docker logout ghcr.io
test "$(docker buildx imagetools inspect "$IMAGE:$beta" | awk '/^Digest:/ {print $2}')" = "${ref#*@}"
bash scripts/check-index.sh "$IMAGE:$beta"
docker pull "$IMAGE:$beta"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$IMAGE:$beta")" = "$REV"
test "$(gh api "$api/commits/main" --jq .sha)" = "$BASE"
test "$(git -C channel cat-file -p HEAD | awk '/^parent / && ++n==2 {print $2}')" = "$REV"
git -C channel push origin HEAD:refs/heads/beta
head=$(git -C channel rev-parse HEAD)
test "$(gh api "$api/commits/beta" --jq .sha)" = "$head"
gh api "$api/contents/beta.json?ref=$head" --jq .content | base64 -d | cmp channel/beta.json -
echo "Бета $beta доступна для установки через https://github.com/$GITHUB_REPOSITORY#beta" >> "$GITHUB_STEP_SUMMARY"
