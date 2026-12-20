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

dir=$(mktemp -d)
trap 'rm -f "$tmp"; rm -rf "$dir"' EXIT
gh() {
  case "$2" in
    */releases\?*) echo '[[{"tag_name":"v1.1-rc.2","prerelease":true,"draft":false},
      {"tag_name":"v1.1-rc.10","prerelease":true,"draft":false},
      {"tag_name":"v1.1-rc.11","prerelease":true,"draft":true},
      {"tag_name":"v1.10-rc.1","prerelease":true,"draft":false}]]' ;;
    *ref=v1.1-rc.10) echo '{"revision":"other","beta":"1.1-rc.10"}' | base64 ;;
    *ref=v1.1-rc.2) echo '{"revision":"tested","beta":"1.1-rc.2","image":"expected"}' | base64 ;;
    *) return 1 ;;
  esac
}
find_manifest repo 1.1 tested "$dir"
test "$(jq -r .image "$dir/manifest")" = expected
test "$(head -1 "$dir/tags")" = v1.1-rc.10
if find_manifest repo 1.1 missing "$dir" 2>/dev/null; then exit 1; fi
echo 'RC manifest selection OK'
