#!/bin/bash
set -euo pipefail
mkdir -p samples assets/sources
cp build/pulsar-alisa-*.tar.gz assets/
cp build/sources/mitrokun.tar.gz assets/sources/
mkdir -p settings
modes=(lite resample48)
if [[ ${SKIP_REFERENCE:-false} != true ]]; then modes=(reference "${modes[@]}"); fi
for kind in "${modes[@]}"; do
    rate=22050
    options=()
    mode="Оригинал"
    expected="Pulsar TTS"
    if [[ $kind == reference ]]; then expected="$PREVIOUS_NAME"; fi
    if [[ $kind == resample48 ]]; then
        mode="Пересчёт · 48 000 Гц"
        rate=48000
    fi
    if [[ $kind != reference ]]; then
        code=native
        if [[ $kind == resample48 ]]; then code=resample48; fi
        printf '{"threads":1,"mode":"%s"}\n' "$code" >settings/options.json
        options=(-v "$PWD/settings/options.json:/data/options.json:ro")
    fi
    image=$IMAGE:$VERSION
    if [[ $kind == reference ]]; then
        image=$PREVIOUS
        mode="Оригинал"
    fi
    net=none
    if [[ $kind == reference ]]; then net=bridge; fi
    cid=$(docker run -d --network "$net" --cpus=2 --memory=2g -e TTS_THREADS=1 -e EXPECTED_TTS="$expected" \
        -v "$PWD/assets:/data/assets-v1" "${options[@]}" -e "ALISA_TEST_RATE=$rate" -v "$PWD/tests:/tests:ro" "$image")
    trap 'docker logs "$cid"; docker rm -f "$cid"' EXIT
    docker exec "$cid" python -c '
import socket,time
for _ in range(240):
    try:
        socket.create_connection(("127.0.0.1",10200),1).close()
        break
    except OSError:
        time.sleep(0.5)
else: raise TimeoutError()'
    stats() {
        if [[ $kind == reference ]]; then
            docker exec "$cid" grep -E "VmRSS|VmHWM" /proc/1/status
        else
            docker exec "$cid" python -c 'from memory import tree; print("VmRSS:", tree(1)["rss_bytes"] // 1024, "kB")'
        fi
    }
    if [[ $kind != reference ]]; then
        # Compare idle RSS after both voice families and text have been released.
        docker exec "$cid" python /tests/voice_switch.py --startup
    fi
    echo "$kind ready"
    idle=$(stats | awk '/VmRSS/ {print int($2/1024)}')
    if [[ $kind != reference ]]; then
        docker logs "$cid" 2>&1 | grep -F "Активный режим звука [$mode]"
    fi
    stats
    if [[ $kind == lite ]]; then
        docker exec "$cid" python -c 'import importlib.util; assert importlib.util.find_spec("torch") is None'
        docker exec "$cid" python -c 'import json,pathlib,sysconfig; assert json.loads((pathlib.Path(sysconfig.get_path("purelib"))/"wyoming_piper/voices.json").read_text()) == {}'
        docker exec "$cid" python /tests/bridge.py
        docker exec "$cid" python /tests/representations.py --voice-dir /voice > samples/representations.json
        python3 -m json.tool samples/representations.json >/dev/null
    fi
    smoke_args=()
    if [[ $kind == reference ]]; then smoke_args=(--reference); fi
    for i in 1 2; do
        docker exec "$cid" python /tests/smoke.py --timeout 60 "${smoke_args[@]}"
        stats
    done
    docker exec -i "$cid" python -c 'import sys;sys.path.insert(0,"/tests");exec(sys.stdin.read())' < lite/series.py
    stats
    rss=$(stats | awk '/VmRSS/ {print int($2/1024)}')
    printf '| %s | %s | %s |\n' "$kind" "$idle" "$rss" >> samples/memory.md
    i=0
    for phrase in "Все уже дома. Закрой двери." "Девятого мая в 6:45 ожидается дождь. На улице 12 °C."; do
        docker exec -i "$cid" python - --host 127.0.0.1 synth --voice ru_RU-alisa-medium --text "$phrase" --out /tmp/out.wav < evaluation/wyoming_tts.py
        docker cp "$cid:/tmp/out.wav" "samples/$kind-$i.wav"
        i=$((i+1))
    done
    docker stop -t 10 "$cid" >/dev/null
    test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
    if [[ $kind != reference ]]; then
        bash scripts/check-logs.sh "$cid"
    fi
    docker rm "$cid"
    trap - EXIT
done
