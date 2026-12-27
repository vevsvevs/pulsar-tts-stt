#!/bin/bash
set -euo pipefail
: "${EXPORT_PLAN:?}" "${PREVIOUS:?}"
mkdir -p exported
python3 - <<'PY'
import json
from pathlib import Path
p=json.loads(Path("lite/update_sources.json").read_text())
Path("export-pypi.txt").write_text("\n".join(f"{n}=={v}" for n,v in p["export_packages"].items() if n not in ("torch","torchaudio"))+"\n")
Path("export-torch.txt").write_text("\n".join(f"{n}=={v}" for n,v in p["export_packages"].items() if n in ("torch","torchaudio"))+"\n")
PY
python3.12 -m venv .export-venv
source .export-venv/bin/activate
pip install --index-url https://download.pytorch.org/whl/cpu -r export-torch.txt
pip install -r export-pypi.txt
pip check
pip freeze --all > exported/export-packages.txt
for name in gigaam wrapper; do
  if [[ $name == gigaam ]]; then
    repo=$(jq -er .gigaam.repository lite/update_sources.json)
    rev=$(jq -er .gigaam.revision lite/update_sources.json)
  else
    repo=$(jq -er .gigaam.wrapper_repository lite/update_sources.json)
    rev=$(jq -er .gigaam.wrapper_revision lite/update_sources.json)
  fi
  [[ $repo =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ && $rev =~ ^[0-9a-f]{40}$ ]]
  git init -q "upstream-$name"
  git -C "upstream-$name" remote add origin "https://github.com/$repo.git"
  git -C "upstream-$name" fetch -q --depth=1 origin "$rev"
  git -C "upstream-$name" checkout --detach FETCH_HEAD
  test "$(git -C "upstream-$name" rev-parse HEAD)" = "$rev"
done
docker pull "$PREVIOUS"
state=$(mktemp -d)
cid=$(docker run -d --memory=1g -p 127.0.0.1:10200:10200 -v "$state:/data" "$PREVIOUS")
trap 'docker logs "$cid" || true; docker rm -f "$cid" || true; sudo rm -rf -- "$state"' EXIT
python evaluation/build_asr_corpus.py exported/corpus
docker rm -f "$cid"
trap 'sudo rm -rf -- "$state"' EXIT
gigaam_rev=$(jq -er .gigaam.revision lite/update_sources.json)
wrapper_rev=$(jq -er .gigaam.wrapper_revision lite/update_sources.json)
asr_version=$(jq -er '.export_packages["onnx-asr"]' lite/update_sources.json)
while read -r generation; do
  [[ $generation =~ ^[0-9]{1,2}$ ]] && (( generation >= 4 ))
  python tools/gigaam_export.py --gigaam-source upstream-gigaam --wrapper-source upstream-wrapper \
    --generation "$generation" --gigaam-revision "$gigaam_rev" --wrapper-revision "$wrapper_rev" \
    --onnx-asr-version "$asr_version" --corpus exported/corpus/cases.json --output "exported/v$generation"
done < <(jq -er '.[]' <<< "$EXPORT_PLAN")
