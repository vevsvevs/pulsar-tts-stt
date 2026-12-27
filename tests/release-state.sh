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
for beta in 1.1.1-rc.1 1.1.1-rc.10; do
  printf '{"beta":"%s","revision":"%s","base":"%s","run":"123","attempt":"1","run_head":"%s","image":"ghcr.io/vevsvevs/pulsar-tts-stt@sha256:%064d"}\n' "$beta" "$rev" "$base" "$base" 1 > beta.json
  git add beta.json
  git update-ref refs/heads/beta "$(git commit-tree "$(git write-tree)" -p HEAD -p "$rev" -m "Pulsar TTS/STT Beta $beta")"
done
git update-ref refs/remotes/origin/beta HEAD
find_manifest 1.1.1-rc.1 selected
test "$(jq -r .beta selected)" = 1.1.1-rc.1
for bad in 1.1.1 latest 1.1.1-rc.9 '1.1.1-rc.*'; do
  if find_manifest "$bad" other; then exit 1; fi
done
printf '{"id":123,"run_attempt":1,"head_sha":"%s","path":".github/workflows/updates.yml","status":"completed","conclusion":"success"}' "$base" > run
verify_run selected run
for change in '.conclusion="failure"' '.head_sha="another"' '.run_attempt=2' '.id=99'; do
  jq "$change" run > bad
  if verify_run selected bad; then exit 1; fi
done
echo 'Exact beta and successful build checks OK'
