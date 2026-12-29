#!/bin/bash
# A numbered beta reserves its version until that build is explicitly retired.
# Accept the previous rc catalog only as a migration input.
next_beta_version() {
  python3 - "$@" <<'PY'
import re, sys

def version(text):
    if not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}', text):
        raise SystemExit('Invalid application version')
    return tuple(map(int, text.split('.')))

stable, beta, requested = sys.argv[1:]
previous = version(re.sub(r'-rc\.[1-9][0-9]*$', '', beta))
a, b, c = max(version(stable), previous)
print('.'.join(map(str, max((a, b, c + 1), version(requested)))))
PY
}

# The previous catalog is the first parent. The second keeps the tested
# sources reachable after removal of all temporary branches.
find_manifest() {
  local beta=$1 out=$2 entry
  [[ $beta != 1.1.2 ]] || return 1
  [[ $beta =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
  entry=$(git log --first-parent --format='%H' --fixed-strings --grep="Pulsar TTS/STT Beta $beta" refs/remotes/origin/beta |
    while read -r sha; do
      # Retired, unpublished 1.1.3 and 1.1.4. Keep their history but never
      # select them or confuse them with a later build with the same number.
      case "$sha" in
        bf708df42833632532a7a59743c1884f3833d808|769600461edf88034285de6a6d6bf51465f929eb) continue ;;
      esac
      if [[ $(git show -s --format=%s "$sha") == "Pulsar TTS/STT Beta $beta" ]]; then echo "$sha"; fi
    done) || return 1
  [[ $entry =~ ^[0-9a-f]{40}$ ]] || return 1
  git show "$entry:beta.json" > "$out" || return 1
  local pinned
  pinned=$(git rev-parse --verify "$entry^2") || return 1
  jq -e --arg b "$beta" --arg rev "$pinned" '
    .beta==$b and .revision==$rev and
    (.base|test("^[0-9a-f]{40}$")) and
    (.run_head|test("^[0-9a-f]{40}$")) and
    (.run|test("^[1-9][0-9]*$")) and (.attempt|test("^[1-9][0-9]*$")) and
    (.image|test("^ghcr[.]io/vevsvevs/pulsar-tts-stt@sha256:[0-9a-f]{64}$"))' "$out" >/dev/null
}

verify_run() {
  jq -e --slurpfile m "$1" '
    .status=="completed" and .conclusion=="success" and
    .head_sha==$m[0].run_head and
    (if $m[0].channel=="diagnostic" then
       .path==".github/workflows/test-speech-beta.yml" and
       .head_branch=="validation/speech-beta-1.1.2" and .event=="push"
     else .path==".github/workflows/updates.yml" end) and
    (.id|tostring)==$m[0].run and (.run_attempt|tostring)==$m[0].attempt
  ' "$2" >/dev/null
}

# Only first-parent commits on main represent published releases. A beta
# can have the same subject on another branch without reserving it here.
check_release_commit() {
  local main=$1 rev=$2 version=$3 published
  [[ $(git show -s --format=%s "$rev") == "Release $version" ]] || return 1
  published=$(git log --first-parent --fixed-strings --grep="Release $version" \
    --format='%H %s' "$main" | awk -v v="$version" 'NF==3 && $2=="Release" && $3==v {print $1}') || return 1
  [[ -z "$published" || "$published" == "$rev" ]]
}

# The catalog's second parent keeps the commit reachable, but GitHub also
# requires changed workflow files to be present on a branch at Publish time.
# Only pin verified commits that differ from their base under workflows/.
workflow_ref() {
  local base=$1 rev=$2 before after
  [[ $base =~ ^[0-9a-f]{40}$ && $rev =~ ^[0-9a-f]{40}$ ]] || return 1
  before=$(git ls-tree "$base" -- .github/workflows) || return 1
  after=$(git ls-tree "$rev" -- .github/workflows) || return 1
  if [[ "$before" != "$after" ]]; then
    printf 'refs/heads/candidates/publish-%s\n' "$rev"
  fi
}

check_workflow_ref() {
  local ref=$1 rev=$2 actual
  [[ -n "$ref" ]] || return 0
  actual=$(git ls-remote --heads origin "$ref" | cut -f1) || return 1
  if [[ "$actual" != "$rev" ]]; then
    echo "::error::Отсутствует или изменена ветка $ref для проверенной ревизии $rev. Публикация остановлена." >&2
    return 1
  fi
}

pin_workflows() {
  local base=$1 rev=$2 ref actual
  # Stage runs in a shallow checkout of the tested revision.
  if ! git cat-file -e "$base^{commit}" 2>/dev/null; then
    git fetch -q --no-tags --depth=1 origin "$base" || return 1
  fi
  ref=$(workflow_ref "$base" "$rev") || return 1
  [[ -n "$ref" ]] || return 0
  actual=$(git ls-remote --heads origin "$ref" | cut -f1) || return 1
  if [[ -z "$actual" ]]; then
    # Empty expected value means create only. Never move an existing branch.
    git push --force-with-lease="$ref:" origin "$rev:$ref" || return 1
  fi
  check_workflow_ref "$ref" "$rev"
}

# After promotion, all other betas with this base are obsolete too.
# Limit removal to cataloged commits, exact ref names and unchanged tips.
retire_workflow_refs() {
  local base=$1 refs parents pulls sha ref
  refs=$(git ls-remote --heads origin 'refs/heads/candidates/publish-*') || return 1
  [[ -n "$refs" ]] || return 0
  pulls=$(git ls-remote origin 'refs/pull/*/head' | cut -f1) || return 1
  parents=$(git log --first-parent --format='%P' --grep='^Pulsar TTS/STT Beta ' refs/remotes/origin/beta |
    awk 'NF >= 2 {print $2}') || return 1
  while read -r sha ref; do
    [[ "$ref" == "refs/heads/candidates/publish-$sha" ]] || continue
    grep -Fxq "$sha" <<< "$parents" || continue
    if grep -Fxq "$sha" <<< "$pulls"; then continue; fi
    [[ $(git show -s --format=%P "$sha") == "$base" ]] || continue
    [[ $(workflow_ref "$base" "$sha") == "$ref" ]] || continue
    git push --force-with-lease="$ref:$sha" origin ":$ref" || return 1
  done <<< "$refs"
}

# The previous numeric 1.1.2 beta is retired. Keep this release pinned
# to the diagnostic image actually tested by the owner.
catalog112=b319277e201e65df3a3ec1bb0bde59b818eee852
release112=dc3817d92604d7273e6e643efc2612ccb1ddf7bb
source112=aa623803cf653452b5d3e33179af0e0285ee777e
image112=ghcr.io/vevsvevs/pulsar-tts-stt@sha256:d6888c875ce00d55bdf741888dfd4de502c417099f07b2fc0a63c481b33db1da

catalog_version() {
  jq -er '(.app_version // .beta) | select(test("^[0-9]+[.][0-9]+[.][0-9]+(-rc[.][1-9][0-9]*)?$"))' "$1"
}

# This catalog predates retirement of the 1.1.3 and 1.1.4 images. Use the
# installed version exactly once, retaining the high-water mark elsewhere.
catalog_counter() {
  if [[ $2 == "$catalog112" ]]; then
    catalog_version "$1"
  else
    jq -er .beta "$1"
  fi
}

stable_image() {
  local version=$1 prefix=$2
  if [[ $version == 1.1.2 ]]; then
    echo "$image112"
  else
    printf '%s:%s\n' "$prefix" "$version"
  fi
}

approved_112() {
  # Already released. Verify the original snapshot and the live HA catalog,
  # allowing maintenance on main without ever resetting it to the release.
  local main=$1 manifest=$2 target=$release112
  git merge-base --is-ancestor "$target" "$main" || return 1
  git diff --quiet "$target" "$main" -- pulsar repository.yaml || return 1
  git merge-base --is-ancestor "$catalog112" refs/remotes/origin/beta || return 1
  git show "$catalog112:beta.json" > "$manifest" || return 1
  jq -e --arg rev "$source112" --arg digest "$image112" '
    .channel=="diagnostic" and .app_version=="1.1.2" and .revision==$rev and .image==$digest
  ' "$manifest" >/dev/null || return 1
  [[ $(git show -s --format=%P "$catalog112^2") == "$source112" ]] || return 1
  local parent
  parent=$(git show -s --format=%P "$target") || return 1
  [[ $parent =~ ^[0-9a-f]{40}$ ]] || return 1
  [[ $(git show -s --format=%P "$parent") == 8c3c662a759d50e52740181da44acd0f665b004d ]] || return 1
  [[ $(git show -s --format=%P "$parent^") == "$(jq -r .base "$manifest")" ]] || return 1
  [[ $(git show "$parent:.github/approved-1.1.2") == "$(git rev-parse "$target^{tree}")" ]] || return 1
  git diff --quiet "$parent" "$target" -- .github/workflows || return 1
  git diff --quiet "$source112" "$target" -- runtime native voices requirements tools licenses || return 1
  [[ $(git rev-parse "$target:pulsar/Dockerfile.source") == "$(git rev-parse "$source112:pulsar/Dockerfile")" ]] || return 1
  [[ $(git rev-parse "$target:pulsar/CHANGELOG.md") == "$(git rev-parse "$catalog112^2:pulsar/CHANGELOG.md")" ]] || return 1
  git show "$source112:pulsar/config.yaml" | sed '/^image: /d' | cmp - <(git show "$target:pulsar/config.yaml") || return 1
  printf '# Pulsar stable image\nFROM %s\n' "$image112" | cmp - <(git show "$target:pulsar/Dockerfile") || return 1
}
