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
