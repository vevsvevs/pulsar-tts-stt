#!/bin/bash
set -euo pipefail
source scripts/release-state.sh
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
git init -q -b main
git config user.name test
git config user.email test@example.org
git commit -qm base --allow-empty
base=$(git rev-parse HEAD)
git commit -qm code --allow-empty
rev=$(git rev-parse HEAD)
git switch -q --orphan beta
git commit -qm initial --allow-empty
test "$(next_beta_version 1.1.1 1.1.1-rc.1 1.1.1)" = 1.1.2
test "$(next_beta_version 1.1.1 1.1.2 1.1.2)" = 1.1.3
test "$(next_beta_version 1.1.2 1.1.2 1.1.2)" = 1.1.3
test "$(next_beta_version 1.1.2 1.1.3 1.2.0)" = 1.2.0
test "$(next_beta_version 1.1.9 1.1.10 1.1.9)" = 1.1.11
if next_beta_version 1.1.1 1.1.2-rc.bad 1.1.2 2>/dev/null; then exit 1; fi
for beta in 1.1.1-rc.1 1.1.2 1.1.5 1.1.20; do
  printf '{"beta":"%s","revision":"%s","base":"%s","run":"123","attempt":"1","run_head":"%s","image":"ghcr.io/vevsvevs/pulsar-tts-stt@sha256:%064d"}\n' "$beta" "$rev" "$base" "$base" 1 > beta.json
  git add beta.json
  git update-ref refs/heads/beta "$(git commit-tree "$(git write-tree)" -p HEAD -p "$rev" -m "Pulsar TTS/STT Beta $beta")"
done
git update-ref refs/remotes/origin/beta HEAD
find_manifest 1.1.5 selected
test "$(jq -r .beta selected)" = 1.1.5
for bad in 1.1.2 1.1.1 latest 1.1.1-rc.1 1.1.2-rc.1 1.1.21 '1.1.*' '1.1.1-rc.*'; do
  if find_manifest "$bad" other; then exit 1; fi
done
printf '{"id":123,"run_attempt":1,"head_sha":"%s","path":".github/workflows/updates.yml","status":"completed","conclusion":"success"}' "$base" > run
verify_run selected run
for change in '.conclusion="failure"' '.head_sha="another"' '.run_attempt=2' '.id=99'; do
  jq "$change" run > bad
  if verify_run selected bad; then exit 1; fi
done
test "$(next_beta_version 1.1.2 1.1.4 1.1.2)" = 1.1.5
test "$(stable_image 1.1.2 registry)" = "$image112"
test "$(stable_image 1.1.5 registry)" = registry:1.1.5
jq '.channel="diagnostic" | .beta="1.1.4" | .app_version="1.1.2"' selected > diagnostic
test "$(catalog_version diagnostic)" = 1.1.2
test "$(catalog_counter diagnostic "$catalog112")" = 1.1.2
test "$(catalog_counter diagnostic "$base")" = 1.1.4
test "$(next_beta_version 1.1.2 "$(catalog_counter diagnostic "$catalog112")" 1.1.2)" = 1.1.3
test "$(catalog_version selected)" = 1.1.5
if verify_run diagnostic run; then exit 1; fi
jq '.event="push" | .head_branch="validation/speech-beta-1.1.2" | .path=".github/workflows/test-speech-beta.yml"' run > validated
verify_run diagnostic validated
if verify_run selected validated; then exit 1; fi
echo 'Exact beta and successful build checks OK'

# An exact first-parent match reserves the number even after a revert.
candidate=$(git commit-tree "$(git write-tree)" -p "$base" -m 'Release 1.1.3')
other=$(git commit-tree "$(git write-tree)" -p "$base" -m 'Release 1.1.30')
retry=$(git commit-tree "$(git write-tree)" -p "$candidate" -m 'Maintenance')
replacement=$(git commit-tree "$(git write-tree)" -p "$retry" -m 'Release 1.1.3')
check_release_commit "$base" "$candidate" 1.1.3
check_release_commit "$candidate" "$candidate" 1.1.3
check_release_commit "$other" "$candidate" 1.1.3
if check_release_commit "$retry" "$replacement" 1.1.3; then exit 1; fi
if check_release_commit "$base" "$other" 1.1.3; then exit 1; fi
echo 'Exact release titles and duplicate version rejection OK'

# Real local refs, including a depth-one checkout like the stage job.
git init -q --bare -b main "$tmp/remote.git"
git remote add origin "file://$tmp/remote.git"
git switch -q main
mkdir -p .github/workflows
echo original > .github/workflows/updates.yml
git add .github
git commit -qm workflows
base=$(git rev-parse HEAD)
git push -q origin main
git switch -qc ordinary
git commit -qm app --allow-empty
pin_workflows "$base" "$(git rev-parse HEAD)"
test -z "$(git ls-remote --heads origin 'refs/heads/candidates/*')"
git switch -qc candidate main
echo changed > .github/workflows/updates.yml
git commit -qam 'update workflow'
rev=$(git rev-parse HEAD)
git push -q origin candidate
ref="refs/heads/candidates/publish-$rev"
test "$(workflow_ref "$base" "$rev")" = "$ref"
test -z "$(workflow_ref "$rev" "$rev")"
if check_workflow_ref "$ref" "$rev" 2>/dev/null; then exit 1; fi
git clone -q --depth=1 --branch candidate "file://$tmp/remote.git" shallow
(
  cd shallow
  if git cat-file -e "$base^{commit}" 2>/dev/null; then exit 1; fi
  pin_workflows "$base" "$rev"
  pin_workflows "$base" "$rev"
)
git push -q origin :refs/heads/candidate
check_workflow_ref "$ref" "$rev"
newer=$(git commit-tree "$(git write-tree)" -p "$base" -m 'newer candidate')
pin_workflows "$base" "$newer"
git switch -q beta
for sha in "$rev" "$newer"; do
  next=$(git commit-tree "$(git write-tree)" -p HEAD -p "$sha" -m "Pulsar TTS/STT Beta $sha")
  git update-ref refs/heads/beta "$next"
done
git update-ref refs/remotes/origin/beta HEAD
# A moved ref must neither be overwritten on retry nor removed on success.
moved=$(git commit-tree "$(git write-tree)" -p "$rev" -m 'unrelated work')
git push -q origin "$moved:$ref"
if pin_workflows "$base" "$rev" 2>/dev/null; then exit 1; fi
retire_workflow_refs "$base"
check_workflow_ref "$ref" "$moved"
test -z "$(git ls-remote --heads origin "refs/heads/candidates/publish-$newer")"
git push -q origin ":$ref"
pin_workflows "$base" "$rev"
git --git-dir="$tmp/remote.git" update-ref refs/pull/42/head "$rev"
retire_workflow_refs "$base"
check_workflow_ref "$ref" "$rev"
git --git-dir="$tmp/remote.git" update-ref -d refs/pull/42/head
retire_workflow_refs "$base"
test -z "$(git ls-remote --heads origin 'refs/heads/candidates/*')"
echo 'Workflow branch retention, retries and guarded cleanup OK'
