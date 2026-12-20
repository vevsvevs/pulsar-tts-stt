#!/bin/bash
set -euo pipefail
source scripts/release-state.sh
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
check() {
  printf '{"tag_name":"v1.1","published_at":"2026-12-19","draft":%s,"prerelease":%s}\n' "$1" "$2" > "$tmp"
  test "$(release_state "$tmp" "$3" v1.1)" = "$4"
}
check false false 1.0 promote
check true false 1.0 draft
check false true 1.0 prerelease
check false false 1.1 installed
check false false 1.2 older
if release_state "$tmp" 1.0 v1.2 2>/dev/null; then exit 1; fi
if check false null 1.0 promote 2>/dev/null; then exit 1; fi
echo 'Release selection OK'
