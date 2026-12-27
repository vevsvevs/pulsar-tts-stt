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
  [[ "$previous_rev" == "$EXPECTED_BETA" || "$previous_rev" == "$REV" ]]
fi
if [[ -f channel/beta.json && $(jq -r .revision channel/beta.json) == "$REV" ]]; then
  beta=$(jq -r .beta channel/beta.json)
  test "$(jq -r .image channel/beta.json)" = "$(cat image.txt)"
else
  number=1
  # Retired release numbers may still be cached by Supervisor or reserved in GHCR.
  if [[ -s channel/beta.json ]]; then
    previous=$(jq -r '.last_candidate // .beta' channel/beta.json)
    python3 - "$VERSION" "$previous" <<'PY3'
import re,sys
def version(s):
    m=re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:-rc\.[0-9]+)?",s)
    if not m: raise ValueError("Invalid beta version")
    return tuple(map(int,m.groups()))
if version(sys.argv[1]) < version(sys.argv[2]):
    raise SystemExit("Refusing to replace a newer beta with an older release")
PY3
    if [[ $previous == "$VERSION"-rc.* && ${previous##*.} =~ ^[0-9]+$ ]]; then
      if (( number <= ${previous##*.} )); then number=$((${previous##*.}+1)); fi
    fi
  fi
  beta="$VERSION-rc.$number"
  bash scripts/catalog.sh "$beta"
  git -C channel add .
  git -C channel fetch -q --no-tags --depth=1 origin "$REV"
  tree=$(git -C channel write-tree)
  next=$(git -C channel commit-tree "$tree" -p HEAD -p "$REV" -m "Pulsar TTS/STT Beta $beta")
  git -C channel update-ref refs/heads/beta "$next"
fi
[[ $beta == "$VERSION"-rc.* && $beta =~ ^[0-9.]+-rc\.[0-9]+$ ]]
pin_workflows "$BASE" "$REV"
ref=$(cat image.txt)
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
if ! docker manifest inspect "$IMAGE:$beta" >/dev/null 2>&1; then
  docker buildx imagetools create --prefer-index=false -t "$IMAGE:$beta" "$ref"
fi
docker logout ghcr.io
test "$(docker buildx imagetools inspect "$IMAGE:$beta" | awk '/^Digest:/ {print $2}')" = "${ref#*@}"
bash scripts/check-index.sh "$IMAGE:$beta"
docker pull "$IMAGE:$beta"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$IMAGE:$beta")" = "$REV"
test "$(gh api "$api/commits/main" --jq .sha)" = "$BASE"
git -C channel push origin HEAD:refs/heads/beta
head=$(git -C channel rev-parse HEAD)
test "$(gh api "$api/commits/beta" --jq .sha)" = "$head"
gh api "$api/contents/beta.json?ref=$head" --jq .content | base64 -d | cmp channel/beta.json -
echo "Бета $beta доступна для установки через https://github.com/$GITHUB_REPOSITORY#beta" >> "$GITHUB_STEP_SUMMARY"
