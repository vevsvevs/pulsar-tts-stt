#!/bin/bash
set -euo pipefail
image=$1
channel=${2:-stable}
name="Pulsar TTS"
case $channel in
  stable) ;;
  dev) name+=" Dev" ;;
  *) echo "Unknown app channel: $channel" >&2; exit 1 ;;
esac
state=$(mktemp -d)
chmod 755 "$state"
echo '{"threads":1}' >"$state/options.json"
for net in none none; do
  cid=$(docker run -e "PULSAR_CHANNEL=$channel" -e "EXPECTED_TTS=$name" -d --network "$net" --memory=1g -v "$state:/data" -v "$PWD/tests:/tests:ro" "$image")
  trap 'docker logs "$cid"; docker rm -f "$cid"' EXIT
  docker exec "$cid" python -c '
import socket,time
for _ in range(240):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(1)
else: raise TimeoutError()'
  docker exec "$cid" python -c 'import urllib.request,json; data=json.load(urllib.request.urlopen("http://127.0.0.1:8099/api/status",timeout=5)); assert data["components"] and "auxiliary" not in data'
  docker exec "$cid" python /tests/smoke.py --timeout 60
  docker exec "$cid" python /tests/voice_switch.py
  # A clean offline start stores only generated ONNX graphs and their indices.
  docker exec "$cid" python -c '
import model_store as s
root = s.graph_cache.ROOT
for family in ("alisa", "gigaedge"):
    assert (root / family / "index.json").is_file(), family
size = sum(p.stat().st_size for p in root.rglob("*")
           if p.is_file() and not p.is_symlink() and not p.name.startswith("."))
assert 0 < size == s.cache_size(), (size, s.cache_size())'
  docker exec "$cid" test ! -e /data/gigaedge/tts
  docker exec "$cid" test ! -e /data/gigaedge/function_calling
  docker exec "$cid" test -s /opt/gigaedge/function_calling/model/function_calling.gguf
  docker exec "$cid" test ! -e /data/ruaccent
  docker exec "$cid" test ! -e /data/assets-v1/sources/mitrokun.tar.gz
  docker exec "$cid" test ! -e /data/gigaam
  docker exec "$cid" test ! -e /data/assets-v1
  docker exec "$cid" test -s /voice/ru_RU-alisa-medium.onnx
  docker stop -t 10 "$cid" >/dev/null
  test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
  bash scripts/check-logs.sh "$cid"
  docker rm "$cid"
  trap - EXIT
done
