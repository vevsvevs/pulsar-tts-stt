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
codes=(ctc e2e_ctc rnnt e2e_rnnt 'GigaAM v3 E2E RNN-T' v4_ctc v4_e2e_ctc v4_rnnt v4_e2e_rnnt 'GigaAM v4 E2E RNN-T')
index=0
for label in "GigaAM v3 CTC" "GigaAM v3 E2E CTC" "GigaAM v3 RNN-T" "GigaAM v3 E2E RNN-T" "GigaAM v3 E2E RNN-T" "GigaAM v4 CTC" "GigaAM v4 E2E CTC" "GigaAM v4 RNN-T" "GigaAM v4 E2E RNN-T" "GigaAM v4 E2E RNN-T"; do
  index=$((index+1))
  net=bridge
  channel=stable
  expected="Pulsar TTS"
  if [[ $index == 5 || $index == 10 ]]; then net=none; channel=beta; expected+=" Beta"; fi
  printf '{"threads":1,"stt":true,"stt_model":"%s","stt_threads":2,"stt_idle":1,"webui":true,"stt_replacements":[{"heard":"ДОМА","replace_with":"ДомФорма"}]}\n' "${codes[index-1]}" > "$state/options.json"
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
  if [[ $index == 5 || $index == 10 ]]; then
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
