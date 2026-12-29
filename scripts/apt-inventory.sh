#!/bin/bash
set -euo pipefail
base=$(python3 -c 'import json; d=json.load(open("lite/update_sources.json"))["python_base"]; print(d["tag"]+"@"+d["digest"])')
# Resolve the proposed base before gathering packages on each CPU. The
# scanner verifies that the registries did not move between these jobs.
if [[ ${SCAN_UPSTREAM:-false} == true && ${SCOPE:-all} =~ ^(all|base)$ ]]; then
  tag=${base%@*}
  digest=$(docker buildx imagetools inspect "$tag" | awk '/^Digest:/ {print $2}')
  [[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
  base="$tag@$digest"
fi
mkdir -p inventory
echo "$base" > inventory/base.txt
docker run --rm "$base" bash -euc '
apt-get update >&2
apt-get -s -y upgrade
native=(patchelf)
if [[ $(dpkg --print-architecture) == arm64 ]]; then native+=(clang-19); fi
apt-get -s -y --no-install-recommends install build-essential patch libsonic-dev git curl ca-certificates ninja-build pkg-config autoconf automake libtool unzip zip xz-utils libssl-dev libcurl4-openssl-dev libcurl4 libgomp1 libstdc++6 "${native[@]}"
' > inventory/apt.txt
python3 - <<'PY'
import json,re
from pathlib import Path
lines=Path("inventory/apt.txt").read_text().splitlines()
# Locale-independent package/version lines from apt simulation.
parts=sorted(set(x.strip() for x in lines if x.startswith("Inst ")))
Path("inventory/packages.json").write_text(json.dumps(parts,sort_keys=True,indent=2)+"\n")
PY
