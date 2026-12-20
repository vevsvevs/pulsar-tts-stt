#!/bin/bash
set -euo pipefail
docker buildx imagetools inspect --raw "$1" | jq -e '
  (.manifests | length)==2 and
  ([.manifests[] | .platform.os + "/" + .platform.architecture] | sort)==["linux/amd64","linux/arm64"] and
  ([.manifests[].digest] | unique | length)==2'
