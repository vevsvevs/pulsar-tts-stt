#!/bin/bash
# Called after prepare.sh, including any generated changes in the comparison.
set -euo pipefail
source scripts/release-state.sh
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# Every reused image comes from a successful activation on this release base.
# Never stack page edits on page edits or Python edits on Python edits.
verified() {
  local commit=$1 run attempt
  [[ $commit =~ ^[a-f0-9]{40}$ ]] || return 1
  git merge-base --is-ancestor "$commit" "$SOURCE" || return 1
  verify_candidate "$commit" "$TARGET_VERSION" "$tmp/candidate" || return 1
  [[ $(jq -er .base "$tmp/candidate") == "$BASE_SHA" ]] || return 1
  run=$(jq -er .run "$tmp/candidate") || return 1
  attempt=$(jq -er .attempt "$tmp/candidate") || return 1
  gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run/attempts/$attempt" > "$tmp/run" || return 1
  verify_run "$tmp/candidate" "$tmp/run"
}

select_mode() {
  local prior prior_mode gap depth
  [[ $SCOPE == pinned && $GITHUB_EVENT_NAME == workflow_dispatch ]] || return 1
  prior=$(git log -1 --first-parent --format=%H "$SOURCE" -- dev.json) || return 1
  verified "$prior" || return 1
  # The two activation files excluded by changes.py must be completely untouched.
  git diff --quiet "$prior" HEAD -- dev.json Dockerfile || return 1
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

test "$(git show -s --format=%P HEAD)" = "$SOURCE"
test "$(app_version config.yaml)" = "$TARGET_VERSION"
if ! select_mode; then
  mode=full origin='' ref='' revision=''
fi
echo "Build mode: $mode, verified parent: ${origin:-none}"
printf 'mode=%s\norigin=%s\nparent_image=%s\nparent_revision=%s\n' \
  "$mode" "$origin" "$ref" "$revision" >> "$GITHUB_OUTPUT"
case "$mode" in
  docs) message='Документация и каталог. Используется проверенный образ.' ;;
  ui) message='Интерфейс. Проверка страниц и API на AMD64 и ARM64.' ;;
  runtime) message='Код приложения. Проверенная основа и функциональные испытания на обеих архитектурах.' ;;
  full) message='Полная сборка и испытания на обеих архитектурах.' ;;
esac
printf '\n### Режим подготовки Dev\n\n%s\n' "$message" >> "$GITHUB_STEP_SUMMARY"
