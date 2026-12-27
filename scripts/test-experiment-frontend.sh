#!/bin/bash
set -euo pipefail
image=$1
state=$(mktemp -d)
out="$PWD/experiment-results"
mkdir -p "$state/assets-v1/sources" "$out"
chmod 755 "$state"
cp build/pulsar-alisa-*.tar.gz "$state/assets-v1/"
cp build/sources/mitrokun.tar.gz "$state/assets-v1/sources/"
cid=
cleanup() {
  local rc=$?
  trap - EXIT
  if [[ -n "$cid" ]]; then docker logs "$cid" || true; docker rm -f "$cid" || true; fi
  sudo -n chown -R "$(id -u):$(id -g)" "$out" || true
  rm -rf "$state" 2>/dev/null || sudo -n rm -rf "$state"
  exit "$rc"
}
trap cleanup EXIT
# Download exactly once, outside measurements, verifying pinned text resources.
docker run --init --rm -v "$state:/data" --entrypoint python "$image" -c \
  'from gigaedge_models import prepare; print(prepare("tts", text_only=True))'
printf '{"threads":1,"tts":true,"tts_model":"Alisa","tts_idle":0,"stt":false,"conversation":false,"mode":"native"}\n' > "$state/options.json"
wait_ready() {
  docker exec "$cid" python -c '
import socket,time
for _ in range(240):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(.5)
else: raise TimeoutError("gateway not ready")'
}
# Alternating, reversed order. Same warmed disk cache, same image/hardware.
for i in 0 1 2 3; do
  variants=(legacy gigaedge gigaedge legacy)
  variant=${variants[i]}
  trial=$out/trial-$i-$variant
  mkdir "$trial"
  cid=$(docker run --init -d --network none --cpus=2 --memory=2g \
    -e PULSAR_EXPERIMENT_FRONTEND="$variant" -e PULSAR_EXPERIMENT_TRACE=1 \
    -v "$state:/data" -v "$PWD/evaluation:/evaluation:ro" -v "$trial:/results" "$image")
  wait_ready
  args=()
  if [[ $i == 0 || $i == 1 ]]; then args=(--wav); fi
  docker exec "$cid" python /evaluation/benchmark_frontend.py --variant "$variant" \
    --trial "$i" --out /results "${args[@]}"
  docker logs "$cid" > "$trial/service.log" 2>&1
  docker stop -t 10 "$cid" >/dev/null
  docker rm "$cid" >/dev/null
  cid=
done
python3 evaluation/summarize_frontend.py "$out"
# One real STT profile verifies the revised metric is completed after loading.
# This is a readiness regression test, not a CPU benchmark.
printf '{"tts":false,"stt":true,"stt_model":"GigaAM v3 CTC","stt_threads":2,"stt_idle":0,"conversation":false}\n' >"$state/options.json"
cid=$(docker run --init -d --memory=2g -v "$state:/data" \
    -v "$PWD/tests:/tests:ro" -v "$out:/results:ro" "$image")
wait_ready
docker exec "$cid" python -c '
import asyncio,json,sys,urllib.request
from pathlib import Path
sys.path.insert(0,"/tests")
from stt import read_pcm,request
def status():
    with urllib.request.urlopen("http://127.0.0.1:8099/api/status",timeout=5) as f:
        return next(x for x in json.load(f)["components"] if x["name"]=="stt")
assert status()["startup_seconds"] is None
text=asyncio.run(asyncio.wait_for(request(read_pcm(Path("/results/trial-0-legacy/home.wav")), paced=True),120))
row=status()
assert text and row["startup_seconds"] is not None,(text,row)
print("STT_READY",row["startup_seconds"],text)
' | tee "$out/stt-readiness.txt"
docker stop -t 10 "$cid" >/dev/null
docker rm "$cid" >/dev/null
cid=
