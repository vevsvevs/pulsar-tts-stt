#!/bin/bash
# The tested commit travels between jobs as a small Git bundle, with no
# temporary branch or tag in the public repository.
set -euo pipefail
test "$(git rev-parse HEAD)" = "$SOURCE"
gh run download "$GITHUB_RUN_ID" -n "plan-$REV" -D "$RUNNER_TEMP/plan"
git fetch --no-tags "$RUNNER_TEMP/plan/plan.bundle" HEAD
test "$(git rev-parse FETCH_HEAD)" = "$REV"
test "$(git show -s --format=%P "$REV")" = "$SOURCE"
git checkout -q --detach "$REV"
