#!/bin/bash
# Full Alisa checks, or just the minimal recordings needed by STT / level checks.
set -euo pipefail
mkdir -p samples settings
suite=${1:-alisa}
case $suite in
  alisa|levels) modes=(lite resample48) ;;
  samples) modes=(lite) ;;
  *) exit 2 ;;
esac
image=$IMAGE:$VERSION
for kind in "${modes[@]}"; do
    code=native rate=22050 mode="Оригинал"
    if [[ $kind == resample48 ]]; then
        code=resample48 rate=48000 mode="Пересчёт · 48 000 Гц"
    fi
    printf '{"threads":1,"mode":"%s"}\n' "$code" > settings/options.json
    cid=$(docker run -d --network none --cpus=2 --memory=2g -e TTS_THREADS=1 -e 'EXPECTED_TTS=Pulsar TTS' \
        -v "$PWD/settings/options.json:/data/options.json:ro" -e "ALISA_TEST_RATE=$rate" -v "$PWD/tests:/tests:ro" "$image")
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
    docker exec "$cid" python /tests/voice_switch.py --startup
    if [[ $suite == alisa ]]; then
        rss() { docker exec "$cid" python -c 'from memory import tree; print(tree(1)["rss_bytes"] // 1048576)'; }
        idle=$(rss)
        docker logs "$cid" 2>&1 | grep -F "Активный режим звука [$mode]"
        if [[ $kind == lite ]]; then
            docker exec "$cid" python -c 'import importlib.util; assert importlib.util.find_spec("torch") is None'
            docker exec "$cid" python -c 'import json,pathlib,sysconfig; assert json.loads((pathlib.Path(sysconfig.get_path("purelib"))/"wyoming_piper/voices.json").read_text()) == {}'
            docker exec "$cid" python /tests/bridge.py
            docker exec "$cid" python /tests/representations.py --voice-dir /voice > samples/representations.json
            python3 -m json.tool samples/representations.json >/dev/null
        fi
        docker exec "$cid" python /tests/smoke.py --timeout 60
        docker exec -i "$cid" python -c 'import sys;sys.path.insert(0,"/tests");exec(sys.stdin.read())' < lite/series.py
        printf '| %s | %s | %s |\n' "$kind" "$idle" "$(rss)" >> samples/memory.md
    fi
    phrases=("Все уже дома. Закрой двери.")
    if [[ $kind == lite ]]; then phrases+=("Девятого мая в 6:45 ожидается дождь. На улице 12 °C."); fi
    for i in "${!phrases[@]}"; do
        docker exec -i "$cid" python - --host 127.0.0.1 synth --voice ru_RU-alisa-medium --text "${phrases[$i]}" --out /tmp/out.wav < evaluation/wyoming_tts.py
        docker cp "$cid:/tmp/out.wav" "samples/$kind-$i.wav"
    done
    docker stop -t 10 "$cid" >/dev/null
    test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
    bash scripts/check-logs.sh "$cid"
    docker rm "$cid"
    trap - EXIT
done
