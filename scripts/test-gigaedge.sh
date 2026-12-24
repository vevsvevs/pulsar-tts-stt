#!/bin/bash
set -euo pipefail
image=$1
fixture=$(realpath "${2:?SDK virtual house fixture required}")
state=$(mktemp -d)
trap 'rm -rf "$state"' EXIT
# Direct native inference and actual call against isolated virtual HA.
docker run --rm --memory=3g -v "$state:/data" -v "$PWD/tests:/tests:ro" -v "$fixture:/fixture:ro" --entrypoint python "$image" /tests/test_gigaedge.py
# Both voices and all output modes. Weight cache must now work offline.
for mode in native resample48 flashsr48; do
  for gender in female male; do
    rate=48000; [[ "$mode" != native ]] || rate=24000
    printf '{"tts_model":"gigaedge_%s","mode":"%s","webui":true,"tts_idle":1}\n' "$gender" "$mode" > "$state/options.json"
    cid=$(docker run --rm -d --memory=2g --network none -v "$state:/data" -v "$PWD/tests:/tests:ro" -e CHECK_RATE="$rate" -e CHECK_VOICE="ru_RU-gigaedge-$gender" "$image")
    trap 'docker logs "$cid" || true; docker rm -f "$cid" || true; rm -rf "$state"' EXIT
    docker exec "$cid" python -c '
import socket,time
for _ in range(120):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(1)
else: raise TimeoutError()'
    docker exec "$cid" python /tests/gigaedge_wyoming.py
    docker exec "$cid" test ! -e /data/assets-v1
    docker logs "$cid"
    docker stop -t 10 "$cid" >/dev/null
    trap 'rm -rf "$state"' EXIT
  done
done
# Run the actual conversation endpoint, still offline, with a localhost-only mock HA.
echo '{"tts":false,"stt":false,"conversation":true,"conversation_idle":1,"conversation_room":"Ванная","ha_mcp_url":"http://127.0.0.1:8124/api/mcp/assist","ha_mcp_token":"pulsar-test","webui":true}' > "$state/options.json"
cid=$(docker run --rm -d --memory=2g --network none -v "$state:/data" -v "$PWD/tests:/tests:ro" -v "$fixture:/fixture:ro" "$image")
trap 'docker logs "$cid" || true; docker rm -f "$cid" || true; rm -rf "$state"' EXIT
docker exec "$cid" python -c '
import socket,time
for _ in range(120):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(1)
else: raise TimeoutError()'
docker exec "$cid" python /tests/gigaedge_conversation_wyoming.py
docker stop -t 10 "$cid" >/dev/null
trap 'rm -rf "$state"' EXIT
