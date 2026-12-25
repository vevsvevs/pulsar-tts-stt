#!/bin/bash
set -euo pipefail
image=$1
state=$(mktemp -d)
cleanup(){ if [[ -n ${cid:-} ]]; then docker logs "$cid"; docker rm -f "$cid"; fi; rm -rf "$state"; }
trap cleanup EXIT
for web in false true; do
  printf '{"tts":false,"stt":false,"webui":%s}\n' "$web" > "$state/options.json"
  cid=$(docker run -d --network none -v "$state:/data" "$image")
  docker exec -e "WEB=$web" "$cid" python -c '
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
if os.environ["WEB"] == "true":
    data=json.load(urllib.request.urlopen("http://127.0.0.1:8099/api/status",timeout=5))
    assert all(c["state"]=="disabled" and c["pid"] is None for c in data["components"])
else:
    s=socket.socket(); assert s.connect_ex(("127.0.0.1",8099)) != 0'
  docker stop -t 10 "$cid" >/dev/null
  test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
  docker rm "$cid"
  cid=
done
# Existing verified Alisa cache, no network; idle frees the entire model worker.
cp -r assets "$state/assets-v1"
printf '{"tts":true,"tts_idle":1,"stt":false,"webui":true}\n' > "$state/options.json"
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
docker exec -e 'EXPECTED_TTS=Pulsar TTS' "$cid" python /tests/smoke.py --timeout 60
docker exec "$cid" python -c '
import json,time,urllib.request
for _ in range(75):
    data=json.load(urllib.request.urlopen("http://127.0.0.1:8099/api/status",timeout=5))
    tts=next(c for c in data["components"] if c["name"]=="tts")
    if tts["state"]=="unloaded":
        assert tts["rss_bytes"]==0 and tts["pss_bytes"]==0
        break
    time.sleep(1)
else: raise TimeoutError("TTS did not unload")'
docker exec -e 'EXPECTED_TTS=Pulsar TTS' "$cid" python /tests/smoke.py --timeout 60
docker stop -t 10 "$cid" >/dev/null
test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
docker rm "$cid"
cid=
