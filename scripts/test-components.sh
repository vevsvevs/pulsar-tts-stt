#!/bin/bash
set -euo pipefail
image=$1
state=$(mktemp -d)
cleanup(){ if [[ -n ${cid:-} ]]; then docker logs "$cid"; docker rm -f "$cid"; fi; rm -rf -- "$state" 2>/dev/null || sudo -n rm -rf -- "$state"; }
trap cleanup EXIT
# A saved legacy option cannot disable the dashboard.
printf '{"tts":false,"stt":false,"conversation":true,"webui":false}\n' > "$state/options.json"
cid=$(docker run -d --network none -v "$state:/data" "$image")
docker exec "$cid" python -c '
import asyncio, json, os, socket, time, urllib.request
from pathlib import Path
from wyoming.client import AsyncTcpClient
from wyoming.info import Describe, Info
for _ in range(60):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(1)
else: raise TimeoutError()
async def check():
    async with AsyncTcpClient("127.0.0.1",10200) as c:
        await c.write_event(Describe().event())
        info=Info.from_event(await c.read_event())
        assert not info.tts and not info.asr and not info.handle
asyncio.run(check())
assert not Path("/data/assets-v1").exists()
assert not Path("/data/gigaam").exists()
assert not Path("/data/gigaedge").exists()
data=json.load(urllib.request.urlopen("http://127.0.0.1:8099/api/status",timeout=5))
assert all(c["state"]=="disabled" and c["pid"] is None for c in data["components"])
assert "auxiliary" not in data'
docker stop -t 10 "$cid" >/dev/null
test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
docker rm "$cid"
cid=
# Use the bundled voice offline and verify that idle frees the entire model worker.
printf '{"tts":true,"tts_idle":1,"stt":false}\n' > "$state/options.json"
cid=$(docker run -d --network none -v "$state:/data" -v "$PWD/tests:/tests:ro" "$image")
docker exec "$cid" python -c '
import socket,time
for _ in range(240):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(1)
else: raise TimeoutError()'
docker exec "$cid" python /tests/voice_switch.py --startup --timed
docker exec "$cid" python -c '
import json,urllib.request
data=json.load(urllib.request.urlopen("http://127.0.0.1:8099/api/status",timeout=5))
row=next(c for c in data["components"] if c["name"]=="frontend")
assert row["pid"] is None and row["shared"] and row["profile"]=="gigaedge", row
assert row["threads"]==1 and not row["consumers"], row'
docker exec -e 'EXPECTED_TTS=Pulsar TTS' "$cid" python /tests/smoke.py --probe --timeout 60
frontend_pid() {
    docker exec "$cid" python -c '
import json,urllib.request
data=json.load(urllib.request.urlopen("http://127.0.0.1:8099/api/status",timeout=5))
row=next(c for c in data["components"] if c["name"]=="frontend")
assert row["pid"] and row["pss_bytes"]>0 and row["rss_bytes"]>0, row
assert row["idle_seconds"]==0 and row["unload_in"] is None and row["consumers"]==["Alisa"], row
print(row["pid"])'
}
shared=$(frontend_pid)
docker exec -e EXPECTED_FRONTEND_PID="$shared" "$cid" python -c '
import json,os,time,urllib.request
for _ in range(75):
    data=json.load(urllib.request.urlopen("http://127.0.0.1:8099/api/status",timeout=5))
    tts=next(c for c in data["components"] if c["name"]=="tts")
    frontend=next(c for c in data["components"] if c["name"]=="frontend")
    if tts["state"]=="unloaded" and frontend["state"]=="unloaded":
        assert tts["rss_bytes"]==0 and tts["pss_bytes"]==0
        assert frontend["pid"] is None and frontend["rss_bytes"]==0 and frontend["pss_bytes"]==0, frontend
        assert data["engines"]=={"pss_bytes":0,"rss_bytes":0}
        print("SHARED_FRONTEND_UNLOADED",os.environ["EXPECTED_FRONTEND_PID"])
        break
    time.sleep(1)
else: raise TimeoutError("TTS did not unload")'
docker exec -e 'EXPECTED_TTS=Pulsar TTS' "$cid" python /tests/smoke.py --probe --timeout 60
reloaded=$(frontend_pid)
test "$reloaded" != "$shared"
echo "SHARED_FRONTEND_RELOAD_OK $shared -> $reloaded"
docker stop -t 10 "$cid" >/dev/null
test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
docker rm "$cid"
cid=
