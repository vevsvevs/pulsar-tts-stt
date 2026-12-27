#!/bin/bash
set -euo pipefail
base=$(python3 -c 'import json; d=json.load(open("lite/update_sources.json"))["python_base"]; print(d["tag"]+"@"+d["digest"])')
mkdir -p inventory
docker run --rm "$base" bash -euc '
apt-get update >&2
apt-get -s -y upgrade
apt-get -s -y --no-install-recommends install build-essential patch libsonic-dev git curl ca-certificates ninja-build pkg-config autoconf automake libtool unzip zip xz-utils libssl-dev libcurl4-openssl-dev libcurl4 libgomp1 libstdc++6
' > inventory/apt.txt
python3 - <<'PY'
import json,re
from pathlib import Path
lines=Path("inventory/apt.txt").read_text().splitlines()
# Locale-independent package/version lines from apt simulation.
parts=sorted(set(x.strip() for x in lines if x.startswith("Inst ")))
Path("inventory/packages.json").write_text(json.dumps(parts,sort_keys=True,indent=2)+"\n")
PY
