#!/bin/bash
# Pure release-policy checks. No network, GitHub credentials or mutable refs.
# Supervisor discovers build.yaml and build.yml recursively in Dev.
set -euo pipefail
source scripts/release-state.sh
test -z "$(find . -type f \( -name build.yaml -o -name build.yml -o -name build.json \) -print -quit)"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"

reject() {
  if "$@" > /dev/null 2>&1; then
    printf 'Unexpectedly accepted: %s\n' "$*" >&2
    exit 1
  fi
}

# Dev retains its number across edits until stable catches up.
for v in 0.0.0 1.1.3 1.10.12 20.0.0; do
  printf 'name: Pulsar TTS/STT Dev\nversion: "%s"\nboot: manual\n' "$v" > config.yaml
  test "$(app_version config.yaml)" = "$v"
  test "$(app_version /dev/stdin < config.yaml)" = "$v"
done
test "$(next_version 1.1.2 1.1.3)" = 1.1.3
test "$(next_version 1.1.3 1.1.3)" = 1.1.4
test "$(next_version 1.1.9 1.1.2)" = 1.1.10
test "$(next_version 1.1.10 1.1.9)" = 1.1.11
test "$(next_version 1.1.9 1.2.0)" = 1.2.0
test "$(next_version 1.9.9 2.0.0)" = 2.0.0
for v in '' v1.1.3 1.1 1.1.3.0 1.1.3-rc.1 1.1.3+dev 01.1.3 1.01.3 1.1.03 '1.1.*' '1.1.3 '; do
  reject valid_version "$v"
  reject next_version 1.1.2 "$v"
  reject next_version "$v" 1.1.3
  printf 'version: "%s"\n' "$v" > config.yaml
  reject app_version config.yaml
done
printf 'version: "1.1.2"\nversion: "1.1.3"\n' > config.yaml
reject app_version config.yaml

digest=$(printf '%064x' 171)
ref="ghcr.io/vevsvevs/pulsar-tts-stt@sha256:$digest"
printf '# Dev\nFROM %s\nCOPY runtime/*.py /app/\n' "$ref" > Dockerfile
test "$(pinned_image Dockerfile)" = "$ref"
test "$(pinned_image /dev/stdin < Dockerfile)" = "$ref"
for invalid in "$image:1.1.3" "$image:latest" "another/image@sha256:$digest" \
               "$image@sha512:$digest" "${ref%?}" "${ref}0" "${ref%?}g" "$ref AS app"; do
  printf 'FROM %s\n' "$invalid" > Dockerfile
  reject pinned_image Dockerfile
done
printf 'FROM %s\nFROM %s\n' "$ref" "$ref" > Dockerfile
reject pinned_image Dockerfile
echo 'Stable and Dev numbering and image pins OK'

# Only the specified attempt of the successful main workflow is eligible.
base=$(printf '%040x' 1)
dev=$(printf '%040x' 2)
jq -n --arg base "$base" '{base:$base,run:"123",attempt:"2"}' > candidate.json
jq -n --arg head "$base" '{id:123,run_attempt:2,head_sha:$head,head_branch:"main",
  path:".github/workflows/updates.yml",event:"workflow_dispatch",status:"completed",conclusion:"success"}' > run.json
verify_run candidate.json run.json
jq '.event="schedule"' run.json > scheduled.json
verify_run candidate.json scheduled.json
for change in '.status="in_progress"' '.conclusion="failure"' '.head_branch="dev"' \
              '.head_sha="another"' '.path=".github/workflows/publish.yml"' '.event="push"' \
              '.event="pull_request"' '.run_attempt=1' '.id=124' 'del(.head_sha)'; do
  jq "$change" run.json > bad.json
  reject verify_run candidate.json bad.json
done

GITHUB_REPOSITORY=vevsvevs/pulsar-tts-stt
gh() {
  case "$*" in
    "api repos/$GITHUB_REPOSITORY/commits/main --jq .sha") echo "$base" ;;
    "api repos/$GITHUB_REPOSITORY/commits/dev --jq .sha") echo "$dev" ;;
    *) return 1 ;;
  esac
}
check_heads "$base" "$dev"
reject check_heads "$dev" "$dev"
reject check_heads "$base" "$base"
gh() { return 1; }
reject check_heads "$base" "$dev"
echo 'Verified workflow identity, attempt and branch drift guards OK'
