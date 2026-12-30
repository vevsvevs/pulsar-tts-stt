#!/bin/bash
# Real Git remote and bundle. Only GitHub API calls and Docker are simulated.
set -euo pipefail
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
unset MODE ORIGIN GIT_INDEX_FILE
export GIT_ALLOW_PROTOCOL=file GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL="$tmp/gitconfig"
export GITHUB_REPOSITORY=vevsvevs/pulsar-tts-stt GITHUB_REPOSITORY_OWNER=owner GITHUB_ACTOR=owner
export GITHUB_RUN_ID=123 GITHUB_RUN_ATTEMPT=1 GITHUB_STEP_SUMMARY="$tmp/summary" GH_TOKEN=fake
export GITHUB_REF=refs/heads/main GITHUB_EVENT_NAME=workflow_dispatch SCOPE=pinned
export GITHUB_OUTPUT="$tmp/output" RUNNER_TEMP="$tmp" REMOTE="$tmp/origin.git"
git config --global user.name test
git config --global user.email test@example.org
git init -q --bare -b main "$REMOTE"
mkdir -p "$tmp/dev"/{pulsar,.github/workflows}
cp -r config.yaml repository.yaml icon.png translations DOCS.md scripts LICENSE THIRD_PARTY_NOTICES Dockerfile "$tmp/dev/"
cp pulsar/{repository.md,README.md} "$tmp/dev/pulsar/"
cp .github/workflows/{publish,updates}.yml "$tmp/dev/.github/workflows/"
cd "$tmp/dev"
source scripts/release-state.sh
git init -qb dev
git remote add origin "file://$REMOTE"
sed -i 's/^version:.*/version: "1.1.2"/' config.yaml
sed -i -E 's|pulsar-tts-stt:[0-9.]+|pulsar-tts-stt:1.1.2|g' pulsar/repository.md
echo '## 1.1.2' > CHANGELOG.md
mkdir "$tmp/stable"
bash scripts/catalog.sh "$tmp/stable"
git -C "$tmp/stable" init -qb main
git -C "$tmp/stable" add -f .
git -C "$tmp/stable" commit -qm 'Existing release'
git -C "$tmp/stable" push -q "file://$REMOTE" main
git fetch -q origin main
BASE=$(git rev-parse origin/main)
git --git-dir="$REMOTE" tag archive-realtime "$BASE"
sed -i 's/1\.1\.2/1.1.3/g' config.yaml pulsar/repository.md
git add .
git commit -qm 'Develop'
git push -q origin dev
SOURCE=$(git rev-parse HEAD)
export BASE SOURCE BASE_SHA="$BASE" GITHUB_SHA="$BASE" VERSION=1.1.3 REQUESTED_VERSION=1.1.3
export TARGET_VERSION=$VERSION PREVIOUS_VERSION=1.1.2 CHECK_ONLY=false
export DIGEST=sha256:$(printf '%064d' 123)
gh() {
  case "$1 $2" in
    'auth setup-git') ;;
    'run download') mkdir -p "$RUNNER_TEMP/plan"; cp "$RUNNER_TEMP/plan.bundle" "$RUNNER_TEMP/plan/" ;;
    "api repos/$GITHUB_REPOSITORY/actions/runs/123/attempts/1")
      jq -n --arg head "$BASE" --arg status "${RESULT:-success}" '{id:123,run_attempt:1,head_sha:$head,head_branch:"main",event:"workflow_dispatch",path:".github/workflows/updates.yml",status:"completed",conclusion:$status}' ;;
    "api repos/$GITHUB_REPOSITORY/commits/"*) git --git-dir="$REMOTE" rev-parse "refs/heads/${2##*/}" ;;
    "api repos/$GITHUB_REPOSITORY/contents/pulsar/config.yaml?ref=main") git --git-dir="$REMOTE" show main:pulsar/config.yaml | base64 ;;
    *) echo "Unexpected gh $*" >&2; return 2 ;;
  esac
}
docker() {
  case "$*" in
    login*) cat >/dev/null ;;
    "pull $image@$DIGEST"|"run --rm --entrypoint python $image@$DIGEST "*) ;;
    "buildx imagetools inspect $image:$VERSION")
      if [[ ! -s "$RUNNER_TEMP/tag" ]]; then echo 'manifest unknown' >&2; return 1; fi
      echo "Digest: $(cat "$RUNNER_TEMP/tag")" ;;
    "buildx imagetools create --prefer-index=false -t $image:$VERSION $image@$DIGEST")
      echo created >> "$RUNNER_TEMP/writes"
      echo "$DIGEST" > "$RUNNER_TEMP/tag" ;;
    "buildx imagetools inspect --raw $image@$DIGEST")
      jq -n '{manifests:[("amd64","arm64") | {digest:.,platform:{os:"linux",architecture:.}}]}' ;;
    inspect*revision*) echo "${IMAGE_REVISION:-$REV}" ;;
    inspect*version*) echo "$VERSION" ;;
    *) echo "Unexpected docker $*" >&2; return 2 ;;
  esac
}
export image
export -f gh docker
bash scripts/select.sh
grep -Fxq "source=$SOURCE" "$GITHUB_OUTPUT"
grep -Fxq 'version=1.1.3' "$GITHUB_OUTPUT"
grep -Fxq 'scan=false' "$GITHUB_OUTPUT"
GITHUB_EVENT_NAME=schedule bash scripts/select.sh
grep -Fxq 'scan=true' "$GITHUB_OUTPUT"
printf '## 1.1.3\n\n- Test\n\n## 1.1.2\n' > CHANGELOG.md
bash scripts/prepare.sh
REV=$(git rev-parse HEAD)
export REV
git clone -q --branch dev "file://$REMOTE" "$tmp/stage"
cd "$tmp/stage"
bash scripts/unpack.sh
echo "$image@$DIGEST" > image.txt
# Late Dev edits must not be overwritten while the image is being tested.
if SOURCE="$BASE" bash scripts/activate-dev.sh; then exit 1; fi
bash scripts/activate-dev.sh
dev=$(git rev-parse HEAD)
test "$(git --git-dir="$REMOTE" rev-parse main)" = "$BASE"
test "$(git --git-dir="$REMOTE" rev-parse dev)" = "$dev"
verify_candidate "$dev" "$VERSION" manifest
git commit -qm 'UI only' --allow-empty
if verify_candidate HEAD "$VERSION" manifest; then exit 1; fi
git checkout -q --detach "$dev"
# First, simulate publishing a documentation-only revision without retagging
# or changing the image, then return to the original candidate for the other tests.
(
  export ORIGIN="$dev" MODE=docs IMAGE_REVISION="$REV" PARENT_IMAGE="$image@$DIGEST"
  echo 'New documentation' >> DOCS.md
  git commit -qam 'Update docs'
  SOURCE=$(git rev-parse HEAD)
  git push -q origin HEAD:dev
  bash scripts/prepare.sh
  REV=$(git rev-parse HEAD)
  bash scripts/reuse-catalog.sh
  CHECK_ONLY=true bash scripts/publish.sh
  if IMAGE_REVISION="$REV" CHECK_ONLY=true bash scripts/publish.sh >/dev/null 2>&1; then exit 1; fi
  test ! -e "$tmp/writes"
  git --git-dir="$REMOTE" update-ref refs/heads/dev "$dev" "$(git rev-parse HEAD)"
)
git checkout -q --detach "$dev"
git config push.followTags true
git tag -a local-only -m 'unrelated tag' "$BASE"
CHECK_ONLY=true bash scripts/publish.sh
test ! -e "$tmp/writes"
if RESULT=failure bash scripts/publish.sh > "$tmp/failed" 2>&1; then exit 1; fi
echo wrong > "$tmp/tag"
if bash scripts/publish.sh > "$tmp/conflict" 2>&1; then exit 1; fi
grep -q 'уже занят' "$tmp/conflict"
rm "$tmp/tag"
test ! -e "$tmp/writes"
test "$(git --git-dir="$REMOTE" rev-parse main)" = "$BASE"
bash scripts/publish.sh
git fetch -q origin main
release=$(git rev-parse origin/main)
test "$(git show -s --format=%P "$release")" = "$BASE"
test "$(git show -s --format=%s "$release")" = 'Release 1.1.3'
test "$(git show "$release:pulsar/Dockerfile" | pinned_image /dev/stdin)" = "$image@$DIGEST"
git show "$release:pulsar/config.yaml" | grep -Fxq 'slug: pulsar_tts_stt'
git diff --exit-code "$BASE" "$release" -- repository.yaml
test "$(git ls-tree --name-only -r "$release" | grep -E '(^|/)config\.yaml$')" = pulsar/config.yaml
test -z "$(git ls-tree "$release" -- scripts tests runtime native dev.json)"
test "$(git --git-dir="$REMOTE" tag)" = archive-realtime
test "$(git --git-dir="$REMOTE" rev-parse refs/tags/archive-realtime)" = "$BASE"
GITHUB_SHA=$release bash scripts/publish.sh
test "$(git --git-dir="$REMOTE" rev-parse main)" = "$release"
test "$(cat "$tmp/writes")" = created
GITHUB_SHA=$release bash scripts/select.sh
grep -Fxq 'version=1.1.4' "$GITHUB_OUTPUT"
echo 'Dev bundle, branch guards, immutable image, stable update, tag-free promotion and retry OK'
