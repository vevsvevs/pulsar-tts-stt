#!/bin/bash
# Exercise the real staging scripts against a private, file-only Git remote.
set -euo pipefail
tmp=$(mktemp -d "$PWD/beta-check.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/scripts"
cp scripts/{beta,catalog,check-index,prepare,release-state,restore-source,publish,select}.sh "$tmp/scripts/"
cd "$tmp"
source scripts/release-state.sh
export GIT_ALLOW_PROTOCOL=file GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL="$tmp/gitconfig"
export GITHUB_REPOSITORY=vevsvevs/pulsar-tts-stt GITHUB_ACTOR=test GH_TOKEN=fake
export GITHUB_RUN_ID=123 GITHUB_RUN_ATTEMPT=1 GITHUB_STEP_SUMMARY="$tmp/summary"
export IMAGE="ghcr.io/$GITHUB_REPOSITORY" REMOTE="$tmp/origin.git"
git config --global user.name test
git config --global user.email test@example.org
git config --global "url.file://$REMOTE.insteadOf" "https://github.com/$GITHUB_REPOSITORY.git"
git init -q --bare -b main "$REMOTE"
git init -q -b main
git remote add origin "file://$REMOTE"

# Minimal stable catalog, independent of the version in the checkout.
mkdir -p pulsar/translations release
echo 'name: Pulsar TTS/STT' > repository.yaml
cp repository.yaml pulsar/config.yaml
printf '%s\n' 'slug: pulsar_tts_stt' 'version: "1.1.2"' 'arch: [amd64, aarch64]' 'boot: auto' >> pulsar/config.yaml
printf '# Pulsar stable image\nFROM %s\n' "$image112" > pulsar/Dockerfile
echo 'FROM scratch' > pulsar/Dockerfile.source
echo '## 1.1.2' > pulsar/CHANGELOG.md
echo "$image112" > README.md
touch LICENSE pulsar/{icon.png,README.md,DOCS.md,translations/ru.yaml}
echo notices > THIRD_PARTY_NOTICES
git add pulsar LICENSE THIRD_PARTY_NOTICES repository.yaml README.md
mkdir -p lite
echo '{}' > lite/update_sources.json
git add lite
git commit -qm stable
BASE=$(git rev-parse HEAD)
export BASE GITHUB_SHA="$BASE" EXPECTED_BETA="$source112"

app=pulsar_tts_stt_beta
git init -q -b beta seed
mkdir "seed/$app"
printf '# Pulsar diagnostic image\nFROM %s\n' "$image112" > "seed/$app/Dockerfile"
jq -n --arg rev "$EXPECTED_BETA" --arg image "$image112" \
  '{beta:"1.1.4",app_version:"1.1.2",channel:"diagnostic",revision:$rev,image:$image}' > seed/beta.json
git -C seed add .
git -C seed commit -qm diagnostic
EXPECTED_CATALOG=$(git -C seed rev-parse HEAD)
echo notes > "seed/$app/CHANGELOG.md"
git -C seed add .
git -C seed commit -qm 'Only release notes changed'
git -C seed push -q "file://$REMOTE" beta

# Bind the migration to the local equivalent of the exact approved catalog.
catalog112=$(git -C seed rev-parse HEAD)
sed -i "s/^catalog112=.*/catalog112=$catalog112/" scripts/release-state.sh
stable=$(catalog_version seed/beta.json)
VERSION=$(next_beta_version "$stable" "$(catalog_counter seed/beta.json "$catalog112")" "$stable")
[[ $stable == 1.1.2 && $VERSION == 1.1.3 ]]
export EXPECTED_CATALOG VERSION REV=''

gh() {
  case "$1 $2" in
    'auth setup-git') ;;
    "api repos/$GITHUB_REPOSITORY/actions/runs/123/attempts/1")
      jq -n --arg head "$BASE" '{id:123,run_attempt:1,head_sha:$head,path:".github/workflows/updates.yml",status:"completed",conclusion:"success"}' ;;
    "api repos/$GITHUB_REPOSITORY/commits/$REV") git --git-dir="$REMOTE" show -s --format=%P "$REV" ;;
    "api repos/$GITHUB_REPOSITORY/commits/"*) git --git-dir="$REMOTE" rev-parse "${2##*/}" ;;
    "api repos/$GITHUB_REPOSITORY/contents/"*)
      local path=${2#*/contents/}
      git --git-dir="$REMOTE" show "${path##*\?ref=}:${path%\?ref=*}" | base64 ;;
    *) return 2 ;;
  esac
}
docker() {
  case "$*" in
    login*) cat >/dev/null ;;
    'logout ghcr.io'|"pull $IMAGE:$VERSION"|"pull $(cat image.txt)"|"run --rm --entrypoint python $(cat image.txt) "*) ;;
    "buildx imagetools inspect $IMAGE:$VERSION")
      if [[ ! -s tag ]]; then echo 'manifest unknown' >&2; return 1; fi
      echo "Digest: $(cat tag)" ;;
    "buildx imagetools create --prefer-index=false -t $IMAGE:$VERSION $(cat image.txt)")
      echo created >> writes
      echo "${7#*@}" > tag ;;
    "buildx imagetools inspect --raw $IMAGE:$VERSION"|"buildx imagetools inspect --raw $(cat image.txt)")
      jq -n '{manifests:[("amd64","arm64") | {digest:.,platform:{os:"linux",architecture:.}}]}' ;;
    inspect*revision*) echo "$REV" ;;
    inspect*version*) echo "$VERSION" ;;
    *) return 2 ;;
  esac
}
export -f gh docker

git push -q origin main
git switch -qc candidate
bash scripts/restore-source.sh
sed -i "s/^version:.*/version: \"$VERSION\"/" pulsar/config.yaml
printf '## %s\n\n- New notes\n' "$VERSION" > pulsar/CHANGELOG.md
cp pulsar/CHANGELOG.md release/changes.md
BASE_SHA=$BASE PREVIOUS_VERSION=$stable TARGET_VERSION=$VERSION GITHUB_OUTPUT="$tmp/plan" bash scripts/prepare.sh
REV=$(git rev-parse HEAD)
grep -Fxq "sha=$REV" plan
test "$(git show -s --format=%s HEAD)" = "Release $VERSION"
test "$(git show -s --format=%P HEAD)" = "$BASE"
printf '%s@sha256:%064d\n' "$IMAGE" 123 > image.txt

current=$(git -C seed rev-parse HEAD)
reject() {
  if bash scripts/beta.sh > "$1.log" 2>&1; then echo "Unexpected promotion: $1"; exit 1; fi
  [[ $(git --git-dir="$REMOTE" rev-parse beta) == "$current" && ! -e writes ]]
  mv channel "$1"
}
reject stale
EXPECTED_CATALOG=$current
echo "${image112#*@}" > tag
reject occupied
grep -q "Тег $VERSION уже занят" occupied.log
rm tag
bash scripts/beta.sh
[[ $(git --git-dir="$REMOTE" show -s --format=%P beta) == "$current $REV" ]]
[[ $(git --git-dir="$REMOTE" rev-parse main) == "$BASE" && ! -e channel/$app/Dockerfile ]]
grep -Fxq "image: $IMAGE" "channel/$app/config.yaml"
grep -Fxq '  PULSAR_CHANNEL: beta' "channel/$app/config.yaml"
cmp release/changes.md "channel/$app/CHANGELOG.md"
git fetch -q origin beta
find_manifest "$VERSION" selected
cmp selected channel/beta.json
mv channel published
bash scripts/beta.sh
[[ $(git -C channel rev-parse HEAD) == "$(git -C published rev-parse HEAD)" ]]
[[ $(jq -r .image selected) == "$(cat image.txt)" && $(cat writes) == created ]]
echo 'Diagnostic to numbered beta, catalog race, immutable tag, source parents and retry OK'

# Even with automatic tag following enabled, publish only the tested commit.
git switch -q main
git --git-dir="$REMOTE" tag archive-realtime "$BASE"
git tag -a local-only -m 'unrelated tag' "$REV"
git config push.followTags true
export GITHUB_REPOSITORY_OWNER=test GITHUB_REF=refs/heads/main GITHUB_EVENT_NAME=workflow_dispatch
export REQUESTED_BETA="$VERSION" GITHUB_OUTPUT="$tmp/output" CHECK_ONLY=false
bash scripts/select.sh
grep -Fxq "source=$REV" output
grep -Fxq 'version=1.1.4' output
CHECK_ONLY=true bash scripts/publish.sh > check.log
test "$(git --git-dir="$REMOTE" rev-parse main)" = "$BASE"
test "$(git --git-dir="$REMOTE" tag)" = archive-realtime
cp tag original-digest
echo "${image112#*@}" > tag
if bash scripts/publish.sh > conflict.log 2>&1; then exit 1; fi
test "$(git --git-dir="$REMOTE" rev-parse main)" = "$BASE"
mv original-digest tag
bash scripts/publish.sh > publish.log
test "$(git --git-dir="$REMOTE" rev-parse main)" = "$REV"
test "$(git --git-dir="$REMOTE" tag)" = archive-realtime
if bash scripts/publish.sh > stale-checkout.log 2>&1; then exit 1; fi
git switch -q --detach "$REV"
GITHUB_SHA="$REV" bash scripts/publish.sh > retry.log
test "$(git --git-dir="$REMOTE" rev-parse main)" = "$REV"
test "$(git --git-dir="$REMOTE" tag)" = archive-realtime
test "$(git --git-dir="$REMOTE" rev-parse refs/tags/archive-realtime)" = "$BASE"
test "$(cat writes)" = created
echo 'Release subject, dry run, image conflict, tag-free promotion and retry OK'
