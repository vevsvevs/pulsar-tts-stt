#!/bin/bash
set -euo pipefail
image=$1
suite=${STT_SUITE:-full}
extra_tts=${STT_EXTRA_TTS:-true}
case "$suite" in full|quick) ;; *) echo "Invalid STT_SUITE: $suite" >&2; exit 1 ;; esac
case "$extra_tts" in true|false) ;; *) echo "Invalid STT_EXTRA_TTS: $extra_tts" >&2; exit 1 ;; esac
state=$(mktemp -d)
# The recognizer begins with an empty store. All voices are bundled.
mkdir "$state/config"
# Check file/option precedence on stable nouns. Different ASR models hear
# the preceding verb differently. Multiword matching is covered by test_recognition.
echo '[{"heard":"дома","replace_with":"низкий приоритет"},{"heard":"двери","replace_with":"ДвериФайл"}]' > "$state/config/stt-replacements.json"
# Verify actual Docker affinity and quota handling without accessing a live HA.
first_cpu=$(python3 -c 'import os; print(min(os.sched_getaffinity(0)))')
for restriction in "--cpuset-cpus=$first_cpu" --cpus=1.5 --cpus=2; do
  docker run --init --rm --network none --tmpfs /data "$restriction" -e LIMIT_CASE="$restriction" --entrypoint python "$image" -c '
import os, settings, gigaam
from web_settings import SettingsControl
case=os.environ["LIMIT_CASE"]
n=min(len(os.sched_getaffinity(0)),2 if case=="--cpus=2" else 1)
cfg=settings.load()
assert not cfg["stt"] and cfg["stt_model"]==gigaam.DEFAULT
assert cfg["stt_threads"]==cfg["conversation_threads"]==n
settings.save(dict.fromkeys(settings.THREAD_FIELDS,12) | {"stt_model":"GigaAM v3 CTC"})
cfg=settings.load()
assert cfg["stt_model"]=="GigaAM v3 CTC" and all(cfg[k]==n for k in settings.THREAD_FIELDS)
for managed in (True,False):
    control=SettingsControl(cfg,managed,None)
    assert control.view()["choices"]["threads"]==list(range(1,n+1))
    try: control.validate({"settings":{"stt_threads":n+1}})
    except settings.SettingsError: pass
    else: raise AssertionError("excess threads accepted")
print("CPU_LIMIT_AND_STT_DEFAULT_OK",case,n)'
done
# Full runs repeat the last model of each generation offline. The short
# route uses the default model for both real recordings and offline preload.
catalog=$(STT_SUITE="$suite" PYTHONPATH=runtime python3 -c '
import os
import gigaam
if os.environ["STT_SUITE"] == "quick":
    print(gigaam.MODELS[gigaam.DEFAULT]+"|"+gigaam.DEFAULT+"|stable")
    raise SystemExit
entries=list(gigaam.MODELS.items())
for i,(label,key) in enumerate(entries):
    print(key+"|"+label+"|stable")
    if i+1==len(entries) or entries[i+1][1].split("_",1)[0]!=key.split("_",1)[0]:
        print(key+"|"+label+"|dev")
')
test -n "$catalog"
mapfile -t cases <<< "$catalog"
check_stt_unloaded() {
  docker exec "$cid" python -c '
import os, sys, time
sys.path.insert(0, "/tests")
from stt import stt_status
startup = sys.argv[1] == "startup"
deadline = time.monotonic() + 70
while time.monotonic() < deadline:
    row = stt_status()
    assert row["label"] == os.environ["CHECK_MODEL"] and row["idle_seconds"] == 60, row
    if startup:
        assert row["requests"] == row["failures"] == 0, row
        assert row["state"] == "unloaded" and row["pid"] is None, row
        assert row["startup_seconds"] is None and row["unload_in"] is None, row
        print("STT_LAZY_START_OK", row["label"])
        break
    assert row["requests"] > 0 and row["startup_seconds"] is not None, row
    if row["state"] == "unloaded" and row["pid"] is None:
        print("STT_UNLOADED", sys.argv[1], row["startup_seconds"])
        break
    time.sleep(1)
else: raise TimeoutError(row)' "$1"
}
for entry in "${cases[@]}"; do
  IFS="|" read -r code label channel <<< "$entry"
  net=bridge
  if [[ $channel == dev ]]; then net=none; fi
  # Never warm both voices for every STT variant. The combined check
  # enables TTS live once after recognition, within the same 1500 MiB.
  printf '{"tts":false,"tts_idle":1,"stt":true,"stt_model":"%s","stt_threads":2,"stt_idle":1,"stt_replacements":[{"heard":"ДОМА","replace_with":"ДомФорма"}]}\n' "$code" > "$state/options.json"
  cid=$(docker run -d --memory=1500m --network "$net" -v "$state:/data" -v "$state/config:/config:ro" -e CHECK_REPLACEMENTS=1 -v "$PWD/tests:/tests:ro" -v "$PWD/samples:/samples:ro" \
    -e "PULSAR_CHANNEL=$channel" -e "STT_SUITE=$suite" -e "CHECK_MODEL=$label" "$image")
  trap 'docker logs "$cid"; docker rm -f "$cid"' EXIT
  docker exec "$cid" python -c '
import socket,time
for _ in range(360):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(1)
else: raise TimeoutError()'
  rss() { docker exec "$cid" python -c 'from memory import tree; print(tree(1)["rss_bytes"] // 1048576)'; }
  check_stt_unloaded startup
  before=$(rss)
  docker exec "$cid" python /tests/stt.py
  after=$(rss)
  echo "STT $label · RSS $before -> $after MiB"
  if [[ $channel == dev || $suite == quick ]]; then
    docker run --init --rm --network none -v "$state:/data:ro" -v "$PWD/tests:/tests:ro" -v "$PWD/samples:/samples:ro" \
      -e "CHECK_MODEL=$label" --entrypoint python "$image" /tests/stt_disconnect_native.py
  fi
  probe=(--stt-only)
  if [[ $channel == dev ]]; then
    check_stt_unloaded idle
    docker logs "$cid" 2>&1 | grep -F 'stt · модель выгружена'
    idle=$(rss)
    echo "RSS after idle $idle MiB"
    docker exec "$cid" python /tests/stt.py
    if [[ $extra_tts == true && $entry == "${cases[-1]}" ]]; then probe=(); fi
    # Change the active model twice with networking disabled. Both the HTTP
    # settings API and the original Wyoming connection must remain available.
    docker exec -i -e 'EXPECTED_TTS=Pulsar TTS Dev' "$cid" python - "${probe[@]}" <<'PY'
import asyncio, json, os, sys, time, urllib.request
from pathlib import Path
from wyoming.client import AsyncTcpClient
from wyoming.info import Describe, Info
import gigaam

headers={'Authorization':'Bearer '+Path('/data/web-admin.token').read_text().strip()}
def api(path='', body=None):
    req=urllib.request.Request('http://127.0.0.1:8099/api/settings'+path,
        data=None if body is None else json.dumps(body).encode(),headers=headers)
    return json.load(urllib.request.urlopen(req,timeout=10))

def apply(**fields):
    headers['X-Pulsar-CSRF']=api()['csrf']
    headers['Content-Type']='application/json'
    job=api(body={'settings':fields})
    assert job['state']=='checking',job
    for _ in range(300):
        result=api('/progress')
        assert result['id']==job['id'] and result['state'] not in ('review','error'),result
        if result['state']=='done': return
        time.sleep(.1)
    raise TimeoutError('settings')

async def check():
    # Only the test container owns this empty, disposable settings file.
    saved=Path('/data/pulsar-settings.json')
    assert not saved.exists()
    original=os.environ['CHECK_MODEL']
    before={p.name for p in gigaam.CACHE.iterdir()}
    if '--stt-only' not in sys.argv:
        sys.path.insert(0, '/tests')
        from memory import tree
        from smoke import run
        from stt import stt_status
        pid = stt_status()['pid']
        apply(tts=True)
        await run(10200, 60, False, probe=True)
        assert pid and stt_status()['pid'] == pid
        print('RSS TTS + STT', tree(1)['rss_bytes'] // 1048576, 'MiB')
    async with AsyncTcpClient('127.0.0.1',10200) as c:
        # On the first offline pass only v3 has been downloaded.
        alternate = gigaam.DEFAULT if gigaam.MODELS[gigaam.DEFAULT] in before else gigaam.ALIASES['v3_ctc']
        assert alternate != original and gigaam.MODELS[alternate] in before
        for label in (original,alternate,original):
            if label != api()['settings']['stt_model']:
                apply(stt_model=label)
            await c.write_event(Describe().event())
            info=Info.from_event(await c.read_event())
            assert [m.name for m in info.asr[0].models]==[label]
            assert {p.name for p in gigaam.CACHE.iterdir()}==before
        if original==list(gigaam.MODELS)[-1]:
            apply(keep_models=False)
            assert {p.name for p in gigaam.CACHE.iterdir()}=={gigaam.MODELS[original]}
            assert gigaam.valid(gigaam.CACHE/gigaam.MODELS[original],gigaam.MODELS[original])
    saved.unlink()  # The next test container reads its own legacy options.
    print('STT_LIVE_CACHE_OK',original)
asyncio.run(check())
PY
  fi
  bash scripts/check-logs.sh "$cid" "${probe[@]}"
  docker stop -t 10 "$cid" >/dev/null
  test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
  docker rm "$cid"
  trap - EXIT
done

# Both routes leave only the selected model on disk. Verify a persistent
# recognizer warms it offline without counting a synthetic request.
[[ $suite == quick || $channel == dev ]]
printf '{"tts":false,"stt":true,"stt_model":"%s","stt_idle":0,"stt_prepack":true,"keep_models":false}\n' "$code" > "$state/options.json"
cid=$(docker run -d --memory=1500m --network none -v "$state:/data" \
  -v "$PWD/tests:/tests:ro" -v "$PWD/samples:/samples:ro" -e "CHECK_MODEL=$label" "$image")
trap 'docker logs "$cid"; docker rm -f "$cid"' EXIT
docker exec -i "$cid" python - <<'PY'
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, '/tests')
from stt import read_pcm, request, wait_preloaded, stt_status
row = wait_preloaded(os.environ['CHECK_MODEL'])
pcm = read_pcm(Path('/samples/lite-0.wav'))
text = asyncio.run(asyncio.wait_for(request(pcm), 60)).lower()
assert 'дом' in text and 'двер' in text, text
used = stt_status()
assert used['pid'] == row['pid'] and used['startup_seconds'] == row['startup_seconds'], used
assert used['requests'] == 1 and used['failures'] == 0, used
print('STT_OFFLINE_PRELOAD_OK', row['label'], row['startup_seconds'])
PY
docker stop -t 10 "$cid" >/dev/null
test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
docker rm "$cid"
trap - EXIT

# Use the last verified model offline. Disposable settings and fast idle timers.
args=()
if [[ $extra_tts == false ]]; then args=(--stt-only); fi
docker run --init --rm --cpus=2 --memory=3g --network none \
  -v "$state/gigaam:/data/gigaam:ro" -v "$PWD/tests:/tests:ro" -v "$PWD/samples:/samples:ro" \
  -e "CHECK_MODEL=$label" --entrypoint python "$image" /tests/test_process_retention_native.py "${args[@]}"
