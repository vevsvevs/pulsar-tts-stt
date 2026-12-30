#!/bin/bash
# Called after prepare.sh, including any generated changes in the comparison.
set -euo pipefail
source scripts/release-state.sh
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# Every reused image comes from a successful activation on this release base.
# Never stack page edits on page edits or Python edits on Python edits.
verified() {
  local commit=$1 version=${2:-$TARGET_VERSION} base=${3:-$BASE_SHA} run attempt
  [[ $commit =~ ^[a-f0-9]{40}$ ]] || return 1
  git merge-base --is-ancestor "$commit" "$SOURCE" || return 1
  verify_candidate "$commit" "$version" "$tmp/candidate" || return 1
  [[ $(jq -er .base "$tmp/candidate") == "$base" ]] || return 1
  run=$(jq -er .run "$tmp/candidate") || return 1
  attempt=$(jq -er .attempt "$tmp/candidate") || return 1
  gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run/attempts/$attempt" > "$tmp/run" || return 1
  verify_run "$tmp/candidate" "$tmp/run"
}

# Release notes can be corrected after publication. Walk only ordinary
# edits of that one file. Keep BASE_SHA at the actual tip for all writes.
published_release() {
  local tip=$BASE_SHA parent change
  local note_edit=$'^:100644 100644 [0-9a-f]{40} [0-9a-f]{40} M\tpulsar/CHANGELOG[.]md$'
  while [[ $(git show -s --format=%s "$tip") != "Release $1" ]]; do
    parent=$(git show -s --format=%P "$tip") || return 1
    [[ $parent =~ ^[a-f0-9]{40}$ ]] || return 1
    change=$(git diff --raw --no-renames --no-abbrev "$parent" "$tip" --) || return 1
    [[ $change =~ $note_edit ]] || return 1
    tip=$parent
  done
  echo "$tip"
}

# Choose tests against the most recent *activation*, not the older image
# underlying a chain of overlays. After Publish, require proof that main
# contains this very activation before using it as a cross-version baseline.
test_baseline() {
  local commit=$1 version release parent
  git diff --quiet "$commit" HEAD -- dev.json Dockerfile || return 1
  version=$(git show "$commit:dev.json" | jq -er .version) || return 1
  if [[ $version == "$TARGET_VERSION" ]]; then
    verified "$commit" || return 1
  else
    release=$(published_release "$version") || return 1
    parent=$(git show -s --format=%P "$release") || return 1
    [[ $parent =~ ^[a-f0-9]{40}$ ]] || return 1
    verified "$commit" "$version" "$parent" || return 1
    [[ $(git show "$BASE_SHA:pulsar/config.yaml" | app_version /dev/stdin) == "$version" ]] || return 1
    [[ $(git show "$BASE_SHA:pulsar/Dockerfile" | pinned_image /dev/stdin) == "$(jq -er .image "$tmp/candidate")" ]] || return 1
    git show -s --format=%B "$release" | grep -Fxq "Dev: $commit" || return 1
  fi
}

select_mode() {
  local prior prior_mode gap depth
  [[ $SCOPE == pinned && $GITHUB_EVENT_NAME == workflow_dispatch ]] || return 1
  [[ -n $baseline && $(jq -er .version "$tmp/candidate") == "$TARGET_VERSION" ]] || return 1
  prior=$baseline
  mode=$(python3 scripts/changes.py "$prior" HEAD) || return 1
  [[ $mode != full ]] || return 1
  for depth in 1 2 3 4; do
    prior_mode=$(jq -r '.mode // "full"' "$tmp/candidate") || return 1
    case "$mode/$prior_mode" in
      docs/docs|ui/docs|ui/ui|runtime/docs|runtime/ui|runtime/runtime)
        prior=$(jq -er .origin "$tmp/candidate") || return 1
        verified "$prior" || return 1
        continue ;;
      docs/full|docs/runtime|docs/ui|ui/full|ui/runtime|runtime/full) ;;
      *) return 1 ;;
    esac
    # Compare again against the actual parent image. A previous overlay may
    # contain edits which are not present in the last incremental diff.
    gap=$(python3 scripts/changes.py "$prior" HEAD) || return 1
    case "$mode/$gap" in
      docs/docs|ui/docs|ui/ui|runtime/docs|runtime/ui|runtime/runtime) ;;
      *) return 1 ;;
    esac
    origin=$prior
    ref=$(jq -er .image "$tmp/candidate") || return 1
    revision=$(jq -er .revision "$tmp/candidate") || return 1
    bash scripts/check-index.sh "$ref" || return 1
    return 0
  done
  return 1
}

if [[ $GITHUB_EVENT_NAME != pull_request ]]; then
  test "$(git show -s --format=%P HEAD)" = "$SOURCE"
fi
test "$(app_version config.yaml)" = "$TARGET_VERSION"
baseline=$(git log -1 --first-parent --format=%H "$SOURCE" -- dev.json)
if [[ -n $baseline ]] && test_baseline "$baseline"; then
  suites=$(python3 -B scripts/test_plan.py "$baseline" HEAD)
else
  baseline=''
  suites=all
fi
if ! select_mode; then
  mode=full origin='' ref='' revision=''
fi
# Every newly built image must at least start offline and serve its pages.
if [[ $suites == none && $mode != docs ]]; then suites=ui; fi
echo "Test groups: $suites, previous activation: ${baseline:-none}"
echo "suites=$suites" >> "$GITHUB_OUTPUT"
echo "Build mode: $mode, verified parent: ${origin:-none}"
printf 'mode=%s\norigin=%s\nparent_image=%s\nparent_revision=%s\n' \
  "$mode" "$origin" "$ref" "$revision" >> "$GITHUB_OUTPUT"
case "$mode" in
  docs) message='Используется проверенный образ без пересборки.' ;;
  ui) message='Интерфейс. Проверка страниц и API на AMD64 и ARM64.' ;;
  runtime) message='Код приложения. Проверенная основа и функциональные испытания на обеих архитектурах.' ;;
  full) message='Полная сборка на обеих архитектурах.' ;;
esac
printf '\n### Режим подготовки Dev\n\n%s\n\nГруппы проверок — `%s`.\n' "$message" "$suites" >> "$GITHUB_STEP_SUMMARY"
