#!/bin/bash
set -euo pipefail
image=$1
state=$(mktemp -d)
# Reuse TTS archives only. The recognizer begins with an empty store.
cp -r assets "$state/assets-v1"
mkdir "$state/config"
echo '[{"heard":"дома","replace_with":"низкий приоритет"},{"heard":"закрой двери","replace_with":"ДвериФайл"}]' > "$state/config/stt-replacements.json"
docker run --rm --network none --entrypoint python -v "$PWD/tests:/tests:ro" "$image" /tests/test_recognition.py
docker run --rm --network none --entrypoint python -v "$PWD/tests:/tests:ro" "$image" /tests/test_gateway.py
docker run --rm --network none --entrypoint python -v "$PWD/tests:/tests:ro" "$image" /tests/test_voice_routing.py
docker run --rm --network none --entrypoint python -v "$PWD/tests:/tests:ro" "$image" /tests/test_worker.py
docker run --rm --network none --entrypoint python -v "$PWD/tests:/tests:ro" "$image" /tests/test_conversation.py
# The runtime catalogue is the test matrix; new generations automatically
# get all four variants and a repeated offline/cache-unload run.
mapfile -t cases < <(PYTHONPATH=runtime python3 -c '
import gigaam
entries=list(gigaam.MODELS.items())
for i,(label,key) in enumerate(entries):
    print(key+"|"+label+"|stable")
    if i+1==len(entries) or entries[i+1][1].split("_",1)[0]!=key.split("_",1)[0]:
        print(key+"|"+label+"|beta")
')
for entry in "${cases[@]}"; do
  IFS="|" read -r code label channel <<< "$entry"
  net=bridge
  expected="Pulsar TTS"
  if [[ $channel == beta ]]; then net=none; expected+=" Beta"; fi
  printf '{"threads":1,"stt":true,"stt_model":"%s","stt_threads":2,"stt_idle":1,"webui":true,"stt_replacements":[{"heard":"ДОМА","replace_with":"ДомФорма"}]}\n' "$code" > "$state/options.json"
  cid=$(docker run -d --memory=1500m --network "$net" -v "$state:/data" -v "$state/config:/config:ro" -e CHECK_REPLACEMENTS=1 -v "$PWD/tests:/tests:ro" -v "$PWD/samples:/samples:ro" \
    -e "PULSAR_CHANNEL=$channel" -e "EXPECTED_TTS=$expected" -e "CHECK_MODEL=$label" "$image")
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
  stt_state() { docker exec "$cid" python -c 'import json,urllib.request; print(next(m["state"] for m in json.load(urllib.request.urlopen("http://127.0.0.1:8099/api/status"))["components"] if m["name"]=="stt"))'; }
  before=$(rss)
  docker exec "$cid" python /tests/stt.py
  after=$(rss)
  echo "STT $label · RSS $before -> $after MiB"
  if [[ $channel == beta ]]; then
    docker exec "$cid" python /tests/smoke.py --timeout 60
    echo "RSS TTS + STT $(rss) MiB"
    for _ in {1..70}; do
      if docker logs "$cid" 2>&1 | grep -F 'модель выгружена' >/dev/null; then break; fi
      sleep 1
    done
    docker logs "$cid" 2>&1 | grep -F 'модель выгружена'
    idle=$(rss)
    echo "RSS after idle $idle MiB"
    # With a separate process, verify the recognizer is stopped (TTS is warm).
    test "$(stt_state)" = unloaded
    docker exec "$cid" python /tests/stt.py
    bash scripts/check-logs.sh "$cid"
  fi
  docker stop -t 10 "$cid" >/dev/null
  test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
  docker rm "$cid"
  trap - EXIT
done
