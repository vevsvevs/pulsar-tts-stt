#!/bin/bash
# Optional third argument is a comma-separated subset of the native checks.
set -euo pipefail
image=${1:?expected a local image}
groups=${3-all}
if [[ $groups == all ]]; then
  groups=frontend,edge,lifecycle,agent,cpu
fi
valid='(frontend|edge|lifecycle|agent|cpu)'
if [[ ! $groups =~ ^$valid(,$valid)*$ ]]; then
  echo "Invalid GigaEdge test groups: $groups" >&2
  exit 2
fi
selected() { [[ ,$groups, == *,"$1",* ]]; }
cpu=false
if selected cpu && [[ $(uname -m) == x86_64 && ${GITHUB_ACTIONS:-} == true ]]; then
  cpu=true
fi
if selected agent || [[ $cpu == true ]]; then
  fixture=$(realpath -e "${2:?SDK virtual house fixture required}")
  test -d "$fixture"
fi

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

wait_wyoming() {
  docker exec "$cid" python -c '
import socket, time
deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    try:
        socket.create_connection(("127.0.0.1", 10200), 1).close()
        break
    except OSError:
        time.sleep(.1)
else: raise TimeoutError("Wyoming listener")'
}

stop_app() {
  docker stop -t 10 "$cid" >/dev/null
  cid=
}

# Bundled voices, normalizers and the agent work without legacy downloads.
shared_status=0
if selected frontend; then
  # The upstream text comparison is independent of audio sample rate.
  docker run --init --rm --network none --memory=3g -v "$PWD/tests:/tests:ro" \
    --entrypoint python "$image" /tests/test_mitrokun_profiles.py || shared_status=$?
  for resample in 0 1; do
    PROBE_48K=$resample bash scripts/test-shared-frontend.sh "$image" "$state" || shared_status=$?
  done
  # Saved live settings override the legacy boot options used below.
  rm -f "$state/pulsar-settings.json" "$state/options.json"
  if (( shared_status != 0 )); then
    echo "::error::Frontend tests failed (exit $shared_status); continuing independent checks"
  fi
fi

if selected edge; then
  docker run --init --rm --network none --memory=3g -v "$state:/data" \
    -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_gigaedge.py edge
  docker run --init --rm --network none -e PATCHED=1 -e CHECK_VITS_POOL=1 \
    -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/inspect_gigaedge.py
  for mode in native resample48; do
    for gender in female male; do
      echo "GigaEdge: offline Wyoming $gender / $mode"
      rate=48000; [[ "$mode" != native ]] || rate=24000
      printf '{"tts_model":"gigaedge_%s","mode":"%s","tts_idle":1,"diagnostics":true}\n' "$gender" "$mode" > "$state/options.json"
      cid=$(docker run --rm -d --memory=2g --network none -v "$state:/data" -v "$PWD/tests:/tests:ro" -e CHECK_RATE="$rate" -e CHECK_VOICE="ru_RU-gigaedge-$gender" "$image")
      wait_wyoming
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
      stop_app
    done
  done
  python3 tests/check_voice_levels.py samples
fi

if selected lifecycle; then
  docker run --init --rm --network none --memory=3g --tmpfs /out \
    -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_graph_cache_native.py --smoke
  # Run both voices against the shared SDK and check independent idle timers.
  echo '{"mode":"native","tts_idle":1,"frontend_profile":"gigaedge","threads":2}' > "$state/options.json"
  cid=$(docker run --rm -d --memory=2g --network none -v "$state:/data" -v "$PWD/tests:/tests:ro" "$image")
  wait_wyoming
  docker exec "$cid" python /tests/voice_switch.py --startup --timed
  docker exec "$cid" python /tests/voice_switch.py --timed
  stop_app
fi

if [[ $cpu == true ]]; then
  bash scripts/test-agent-cpu.sh "$image" "$state" "$fixture"
fi

# Standalone and Supervisor scenarios use the same local-only virtual HA.
start_agent() {
  cid=$(docker run --rm -d --memory=2g --network none "$@" \
    -v "$state:/data" -v "$PWD/tests:/tests:ro" -v "$fixture:/fixture:ro" \
    --entrypoint sh "$image" -ec 'python /tests/virtual_ha.py &
    python -c "import socket,time
for _ in range(100):
    try:
        socket.create_connection((\"127.0.0.1\",80),1).close(); break
    except OSError: time.sleep(.1)
else: raise TimeoutError()"
    exec python /app/boot.py')
  wait_wyoming
}

if selected agent; then
  echo 'GigaEdge: direct virtual-house Assist'
  docker run --init --rm --network none --memory=3g -v "$state:/data" \
    -v "$PWD/tests:/tests:ro" -v "$fixture:/fixture:ro" --entrypoint python "$image" /tests/test_gigaedge.py agent
  # Startup failures use the same verified weights, with no route to a live HA.
  docker run --init --rm --network none --add-host supervisor:127.0.0.1 --memory=2g \
    -v "$state:/data:ro" -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/agent_startup_native.py

  # When run independently there may be no previous speech session.
  # Seed stale indices so graph cleanup cannot pass on an empty directory.
  docker run --rm --network none -v "$state:/data" --entrypoint sh "$image" -ec '
    for voice in alisa gigaedge; do
      dir=/data/graph-cache/$voice
      mkdir -p "$dir"
      test -s "$dir/index.json" || echo "{}" > "$dir/index.json"
    done'
  echo "GigaEdge: offline Wyoming conversation, unload and reload"
  echo '{"tts":false,"stt":false,"conversation":true,"conversation_area_id":"ванная","conversation_idle":1,"diagnostics":true}' > "$state/options.json"
  start_agent --add-host supervisor:127.0.0.1 -e SUPERVISOR_TOKEN=pulsar-test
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
  stop_app

  # Direct access without Supervisor; same verified weights, same virtual house.
  echo "GigaEdge: standalone direct Home Assistant and Wyoming peer restriction"
  rm -f "$state/pulsar-settings.json"
  echo '{"tts":false,"stt":false,"conversation":true,"ha_url":"http://127.0.0.1","ha_token":"pulsar-test","conversation_idle":1}' > "$state/options.json"
  # Restart with the exact same HA endpoint, fixture, settings and data volume.
  for check in --standalone --standalone-restart; do
    start_agent
    docker exec "$cid" python /tests/gigaedge_conversation_wyoming.py "$check"
    stop_app
  done
fi

exit "$shared_status"
