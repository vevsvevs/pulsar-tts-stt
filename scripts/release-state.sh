#!/bin/bash
# The previous catalog is the first parent. The second keeps the tested
# sources reachable after removal of all temporary branches.
find_manifest() {
  local beta=$1 out=$2 entry
  [[ $beta =~ ^[0-9]+\.[0-9]+\.[0-9]+-rc\.[1-9][0-9]*$ ]] || return 1
  entry=$(git log --first-parent --format='%H' --fixed-strings --grep="Pulsar TTS/STT Beta $beta" refs/remotes/origin/beta |
    while read -r sha; do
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
    .path==".github/workflows/updates.yml" and .head_sha==$m[0].run_head and
    (.id|tostring)==$m[0].run and (.run_attempt|tostring)==$m[0].attempt
  ' "$2" >/dev/null
}
