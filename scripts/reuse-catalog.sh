#!/bin/bash
# Nothing in the runnable image changed. Keep its exact digest and labels.
set -euo pipefail
source scripts/release-state.sh
test "$MODE" = docs
test "$(python3 scripts/changes.py "$ORIGIN" "$REV")" = docs
test "$(pinned_image Dockerfile)" = "$PARENT_IMAGE"
test "$(git show "$ORIGIN:dev.json" | jq -er .image)" = "$PARENT_IMAGE"
bash scripts/check-index.sh "$PARENT_IMAGE"
echo "$PARENT_IMAGE" > image.txt
awk '/^## / && ++n==2 {exit} {print}' CHANGELOG.md >> "$GITHUB_STEP_SUMMARY"
bash scripts/activate-dev.sh
