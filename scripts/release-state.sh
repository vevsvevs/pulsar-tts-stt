#!/bin/bash
# Decide from current REST metadata. Never trust a flag copied from an event.
release_state() {
  local metadata=$1 current=$2 requested=$3
  jq -er --arg current "$current" --arg tag "$requested" '
    if .tag_name != $tag then error("release tag mismatch")
    elif .draft == true then "draft"
    elif .prerelease == true then "prerelease"
    elif .draft != false or .prerelease != false or .published_at == null
      then error("incomplete release metadata")
    elif $tag == ("v"+$current) then "installed"
    elif (($tag[1:]|split(".")|map(tonumber)) < ($current|split(".")|map(tonumber))) then "older"
    else "promote" end' "$metadata"
}

# Read the manifest from the RC tag, even after the beta branch has moved.
# Match the exact source revision, never just the latest RC number.
find_manifest() {
  local api=$1 version=$2 rev=$3 dir=$4 tag
  gh api "$api/releases?per_page=100" --paginate --slurp |
    jq -r --arg prefix "v$version-rc." '
      [.[][] | select(.prerelease and (.draft|not)) | .tag_name
        | select(startswith($prefix) and (ltrimstr($prefix)|test("^[0-9]+$")))]
      | sort_by(ltrimstr($prefix)|tonumber) | reverse[]' > "$dir/tags"
  while read -r tag; do
    gh api "$api/contents/beta.json?ref=$tag" --jq .content | base64 -d > "$dir/manifest"
    if jq -e --arg rev "$rev" --arg tag "$tag" '
        .revision==$rev and ("v"+.beta)==$tag' "$dir/manifest" >/dev/null; then
      return 0
    fi
  done < "$dir/tags"
  echo "::error::Не найдена проверенная бета для $rev" >&2
  return 1
}
