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
printf '{"threads":1,"tts":false,"tts_model":"Alisa","tts_idle":0,"stt":false,"conversation":false,"mode":"native"}\n' > "$state/options.json"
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
# A live enable leaves the first synthesis cold, as required by the benchmark.
# Each trial uses the same image and hardware and starts with fresh graphs.
for i in 0 1 2 3; do
  variants=(legacy gigaedge gigaedge legacy)
  variant=${variants[i]}
  trial=$out/trial-$i-$variant
  mkdir "$trial"
  cid=$(docker run --init -d --network none --cpus=2 --memory=2g \
    -e PULSAR_EXPERIMENT_FRONTEND="$variant" -e PULSAR_EXPERIMENT_TRACE=1 \
    -v "$state:/data" -v "$PWD/evaluation:/evaluation:ro" -v "$trial:/results" "$image")
  wait_ready
  docker exec -i "$cid" python - <<'PY'
import json, time, urllib.request
from pathlib import Path

headers = {'Authorization': 'Bearer ' + Path('/data/web-admin.token').read_text().strip()}
def settings(path='', body=None):
    req = urllib.request.Request('http://127.0.0.1:8099/api/settings' + path,
        data=json.dumps(body).encode() if body is not None else None, headers=headers)
    with urllib.request.urlopen(req, timeout=5) as response:
        return json.load(response)

view = settings()
assert not view['error'] and not view['settings']['tts'], view['error']
headers.update({'Content-Type': 'application/json', 'X-Pulsar-CSRF': view['csrf']})
job = settings(body={'settings': {'tts': True}})
assert job['state'] == 'checking', job
for _ in range(300):
    step = settings('/progress')
    assert step['id'] == job['id'] and step['state'] not in ('error', 'review'), step
    if step['state'] == 'done':
        assert settings()['settings']['tts']
        break
    time.sleep(.1)
else:
    raise TimeoutError('enabling TTS')
PY
  args=()
  if [[ $i == 0 || $i == 1 ]]; then args=(--wav); fi
  docker exec "$cid" python /evaluation/benchmark_frontend.py --variant "$variant" \
    --trial "$i" --out /results "${args[@]}"
  docker logs "$cid" > "$trial/service.log" 2>&1
  docker stop -t 10 "$cid" >/dev/null
  docker rm "$cid" >/dev/null
  cid=
  # Live settings would otherwise override the next trial or the STT options.
  rm -f "$state/pulsar-settings.json"
done
python3 evaluation/summarize_frontend.py "$out"
# One real STT profile verifies the revised metric is completed after loading.
# This is a readiness regression test, not a CPU benchmark.
printf '{"tts":false,"stt":true,"stt_model":"GigaAM v3 CTC","stt_threads":2,"stt_idle":0,"conversation":false}\n' >"$state/options.json"
cid=$(docker run --init -d --memory=2g -v "$state:/data" \
    -v "$PWD/tests:/tests:ro" -v "$out:/results:ro" "$image")
wait_ready
docker exec "$cid" python -c '
import asyncio,sys
from pathlib import Path
sys.path.insert(0,"/tests")
from stt import read_pcm,request,wait_preloaded,stt_status
ready=wait_preloaded("GigaAM v3 CTC")
text=asyncio.run(asyncio.wait_for(request(read_pcm(Path("/results/trial-0-legacy/home.wav")), paced=True),120))
row=stt_status()
assert text and row["startup_seconds"] == ready["startup_seconds"],(text,row)
assert row["pid"] == ready["pid"] and row["requests"] == 1 and not row["failures"],row
print("STT_READY",row["startup_seconds"],text)
' | tee "$out/stt-readiness.txt"
docker stop -t 10 "$cid" >/dev/null
docker rm "$cid" >/dev/null
cid=
