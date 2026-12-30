#!/bin/bash
set -euo pipefail
image=$1
fixture=$(realpath "${2:?SDK virtual house fixture required}")
state=$(mktemp -d)
cid=
cleanup() {
  local rc=$?
  trap - EXIT
  if [[ -n "$cid" ]]; then
    docker logs "$cid" || true
    docker rm -f "$cid" || true
  fi
  # Generated graphs may belong to root. Remove only the test directory.
  if ! rm -rf -- "$state" 2>/dev/null; then
    sudo -n rm -rf -- "$state"
  fi
  exit "$rc"
}
trap cleanup EXIT
# Run the new shared-frontend gate before the independent native/Assist
# scenarios. Both suites reuse the same verified model cache; a failure in
# either suite must fail the job, but must not hide the other suite's result.
mkdir -p "$state/assets-v1"
cp -a assets/. "$state/assets-v1/"
PYTHONPATH=runtime:lite python3 tests/test_bundled_conversation.py
for suite in graph_cache modular_frontend playback retained_children; do
  docker run --init --rm --network none -v "$PWD/tests:/tests:ro" --entrypoint python "$image" "/tests/test_${suite}.py"
done
docker run --init --rm --network none --memory=3g --tmpfs /out \
  -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_graph_cache_native.py --smoke
docker run --init --rm --network none --memory=3g -v "$state:/data" --entrypoint python "$image" \
  -c 'from gigaedge_models import prepare; prepare("tts")'
shared_status=0
for resample in 0 1; do
  PROBE_48K=$resample bash scripts/test-shared-frontend.sh "$image" "$state" || shared_status=$?
done
# Restore legacy test options for the remaining scenarios. The shared test
# saves its settings to this disposable directory; those settings take
# precedence over options.json if left behind.
rm -f "$state/pulsar-settings.json" "$state/options.json"
if (( shared_status != 0 )); then
  echo "::error::Shared frontend tests failed (exit $shared_status); continuing independent GigaEdge checks"
fi
# TTS still requires a parent other than PID 1. Conversation also supports
# the gateway as container init and checks its exact PID.
docker run --rm --network none --entrypoint python -v "$PWD/tests:/tests:ro" "$image" /tests/test_agent_startup.py
docker run --rm --network none --entrypoint python -v "$PWD/tests:/tests:ro" "$image" /tests/test_diagnostics.py
docker run --rm --network none --entrypoint python -v "$PWD/tests:/tests:ro" "$image" /tests/test_integrated_agent.py
docker run --init --rm --network none --entrypoint python -v "$PWD/tests:/tests:ro" "$image" /tests/test_shared_sdk.py
docker run --rm --network none -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_voice_routing.py
docker run --rm --network none -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_tts_stream.py
docker run --init --rm --network none -e PATCHED=1 -e CHECK_VITS_POOL=1 -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/inspect_gigaedge.py
docker run --rm --network none -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_memory.py
docker run --rm --network none -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_ha_assist.py
docker run --init --rm --network none -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_gateway.py StandaloneBoundary
echo 'GigaEdge: direct native inference and virtual-house Assist'
docker run --init --rm --network none --memory=3g -v "$state:/data" -v "$PWD/tests:/tests:ro" -v "$fixture:/fixture:ro" --entrypoint python "$image" /tests/test_gigaedge.py
# Startup failures use the same verified weights, with no route to a live HA.
docker run --init --rm --network none --add-host supervisor:127.0.0.1 --memory=2g \
  -v "$state:/data:ro" -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/agent_startup_native.py
if [[ $(uname -m) == x86_64 && "${GITHUB_ACTIONS:-}" == true ]]; then
  bash scripts/test-agent-cpu.sh "$image" "$state" "$fixture"
fi
# Both voices and all output modes. Shared text sources must work offline.
mkdir -p "$state/assets-v1/sources"
cp build/sources/mitrokun.tar.gz "$state/assets-v1/sources/"
for mode in native resample48; do
  for gender in female male; do
    echo "GigaEdge: offline Wyoming $gender / $mode"
    rate=48000; [[ "$mode" != native ]] || rate=24000
    printf '{"tts_model":"gigaedge_%s","mode":"%s","tts_idle":1,"diagnostics":true}\n' "$gender" "$mode" > "$state/options.json"
    cid=$(docker run --rm -d --memory=2g --network none -v "$state:/data" -v "$PWD/tests:/tests:ro" -e CHECK_RATE="$rate" -e CHECK_VOICE="ru_RU-gigaedge-$gender" "$image")
    docker exec "$cid" python -c '
import socket,time
for _ in range(120):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(1)
else: raise TimeoutError()'
    # Do not let a transient "Alisa + GigaEdge" row mask the selected gender.
    docker exec "$cid" python /tests/voice_switch.py --startup --timed
    docker exec "$cid" python /tests/gigaedge_wyoming.py
    mkdir -p samples
    docker cp "$cid:/tmp/gigaedge-example.wav" "samples/gigaedge-$gender-$mode-0.wav"
    docker exec "$cid" test -s /voice/ru_RU-alisa-medium.onnx
    docker logs "$cid" > "$state/tts.log" 2>&1
    cat "$state/tts.log"
    grep -F 'Первый звук, всего  ' "$state/tts.log"
    grep -F 'Профиль  GigaEdge SDK' "$state/tts.log"
    grep -F 'Синтез ' "$state/tts.log" | grep -F 'RTF '
    grep -F 'До начала синтеза после отправки  ' "$state/tts.log"
    grep -F 'Синтез до первого PCM  ' "$state/tts.log"
    if grep -F 'Все уже дома' "$state/tts.log" >/dev/null; then
      echo '::error::Text logging was not enabled'
      exit 1
    fi
    docker stop -t 10 "$cid" >/dev/null
    cid=
  done
done
python3 tests/check_voice_levels.py samples
# All voices from one HA integration, with no config change or restart.
echo "GigaEdge: live engine and speaker switching"
cp -a assets/. "$state/assets-v1/"
echo '{"mode":"native","tts_idle":0}' > "$state/options.json"
cid=$(docker run --rm -d --memory=2g --network none -v "$state:/data" -v "$PWD/tests:/tests:ro" "$image")
docker exec "$cid" python -c '
import socket,time
for _ in range(240):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(0.5)
else: raise TimeoutError()'
docker exec "$cid" python /tests/voice_switch.py --startup
docker exec "$cid" python /tests/voice_switch.py
docker stop -t 10 "$cid" >/dev/null
cid=
# Run both voices against the shared SDK and check independent idle timers.
echo '{"mode":"native","tts_idle":1,"frontend_profile":"gigaedge","frontend_threads":2}' > "$state/options.json"
cid=$(docker run --rm -d --memory=2g --network none -v "$state:/data" -v "$PWD/tests:/tests:ro" "$image")
docker exec "$cid" python -c '
import socket,time
for _ in range(240):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(0.5)
else: raise TimeoutError()'
docker exec "$cid" python /tests/voice_switch.py --startup --timed
docker exec "$cid" python /tests/voice_switch.py --timed
docker stop -t 10 "$cid" >/dev/null
cid=
# Run the actual conversation endpoint, still offline, with a localhost-only mock HA.
echo "GigaEdge: offline Wyoming conversation, unload and reload"
echo '{"tts":false,"stt":false,"conversation":true,"conversation_area_id":"ванная","conversation_idle":1,"diagnostics":true}' > "$state/options.json"
cid=$(docker run --rm -d --memory=2g --network none --add-host supervisor:127.0.0.1 \
    -e SUPERVISOR_TOKEN=pulsar-test -v "$state:/data" -v "$PWD/tests:/tests:ro" \
    -v "$fixture:/fixture:ro" --entrypoint sh "$image" -c 'python /tests/virtual_ha.py &
    python -c "import socket,time
for _ in range(100):
    try:
        socket.create_connection((\"127.0.0.1\",80),1).close(); break
    except OSError: time.sleep(.1)
else: raise TimeoutError()"
    exec python /app/boot.py')
docker exec "$cid" python -c '
import socket,time
for _ in range(120):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(1)
else: raise TimeoutError()'
# Starting with TTS disabled clears the previous session without rebuilding it.
docker exec "$cid" test ! -e /data/graph-cache/alisa/index.json
docker exec "$cid" test ! -e /data/graph-cache/gigaedge/index.json
docker exec "$cid" python /tests/gigaedge_conversation_wyoming.py
docker logs "$cid" > "$state/agent.log" 2>&1
grep -F '[Conversation #' "$state/agent.log"
grep -F 'Вызовов MCP ' "$state/agent.log"
grep -F 'KV  с диска' "$state/agent.log"
if grep -E 'Включи свет|ci-dialogue|assist_satellite.bath|pulsar-test' "$state/agent.log" >/dev/null; then
  echo '::error::Unexpected private data in agent logs'
  exit 1
fi
docker exec "$cid" python -c 'import json,pathlib; assert json.loads(pathlib.Path("/data/pulsar-settings.json").read_text())["conversation"]; assert not pathlib.Path("/data/options.json").exists(); print("SUPERVISOR_SETTINGS_MIGRATION_OK")'
docker stop -t 10 "$cid" >/dev/null
cid=

# Direct access without Supervisor; same verified weights, same virtual house.
echo "GigaEdge: standalone direct Home Assistant and Wyoming peer restriction"
rm -f "$state/pulsar-settings.json"
echo '{"tts":false,"stt":false,"conversation":true,"ha_url":"http://127.0.0.1","ha_token":"pulsar-test","conversation_idle":1}' > "$state/options.json"
# Restart with the exact same HA endpoint, fixture, settings and data volume.
for check in --standalone --standalone-restart; do
  cid=$(docker run --rm -d --memory=2g --network none  \
    -v "$state:/data" -v "$PWD/tests:/tests:ro" \
    -v "$fixture:/fixture:ro" --entrypoint sh "$image" -c 'python /tests/virtual_ha.py &
    python -c "import socket,time
for _ in range(100):
    try:
        socket.create_connection((\"127.0.0.1\",80),1).close(); break
    except OSError: time.sleep(.1)
else: raise TimeoutError()"
    exec python /app/boot.py')
  docker exec "$cid" python -c '
import socket,time
for _ in range(120):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(1)
else: raise TimeoutError()'
  docker exec "$cid" python /tests/gigaedge_conversation_wyoming.py "$check"
  docker stop -t 10 "$cid" >/dev/null
  cid=
done


# Do not publish an image when the earlier shared-frontend gate failed.
exit "$shared_status"
