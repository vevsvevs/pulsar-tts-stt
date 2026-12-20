"""Prepare original resources from verified archives and enter Wyoming."""

import http.client
import json
import os
import shutil
import socket
import sys
import sysconfig
import tempfile
from pathlib import Path

sys.path.insert(0, "/tools")
import importlib.metadata

import assets
import prepare
import run


def install():
    cache = Path("/data/assets-v1")
    cache.mkdir(parents=True, exist_ok=True)
    print("Проверка локальных данных Alisa и словарей")
    packages = Path(sysconfig.get_path("purelib"))
    with tempfile.TemporaryDirectory() as tmp:
        dst = assets.stage(cache, Path(tmp))
        wy = dst / "wyoming_piper"
        shutil.copyfile(prepare.CONFIG / "user.txt", wy / "user.txt")
        (wy / "voices.json").write_text(json.dumps({}))
        shutil.copytree(wy, packages / "wyoming_piper", dirs_exist_ok=True)
        shutil.copytree(
            dst / "espeak-ng-data",
            packages
            / ("piper_tts" if (packages / "piper_tts").is_dir() else "piper")
            / "espeak-ng-data",
            dirs_exist_ok=True,
        )
        shutil.copytree(dst / "voice", "/voice", dirs_exist_ok=True)


def discover():
    token = os.environ.pop("SUPERVISOR_TOKEN", None)
    if not token:
        return
    host = socket.gethostname().replace("_", "-")
    data = {"service": "wyoming", "config": {"uri": f"tcp://{host}:10200"}}
    conn = http.client.HTTPConnection("supervisor", timeout=5)
    try:
        conn.request(
            "POST",
            "/discovery",
            json.dumps(data),
            {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        print("Wyoming discovery", host, conn.getresponse().status)
    except (OSError, http.client.HTTPException) as exc:
        print("Автообнаружение недоступно", exc)
    finally:
        conn.close()


if __name__ == "__main__":
    os.environ.setdefault("TTS_THREADS", "1")
    install()
    path = Path("/data/options.json")
    settings = json.loads(path.read_text()) if path.exists() else {}
    import output_mode

    mode = settings.get("mode", output_mode.ORIGINAL)
    print(
        output_mode.NAME,
        "· Wyoming",
        importlib.metadata.version("wyoming"),
        "· Wyoming Piper",
        importlib.metadata.version("wyoming-piper"),
    )
    threads = run.threads(path, os.environ)
    output_mode.activate(mode, threads)
    print(
        "Piper",
        importlib.metadata.version("piper-tts"),
        "· ONNX Runtime",
        importlib.metadata.version("onnxruntime"),
        "· Silero Stress",
        Path("/app/stress.version").read_text().strip(),
        "· FlashSR",
        assets.PINS["flashsr"]["revision"][:12],
    )
    import recognition

    engine = recognition.configure(settings)
    discover()
    print(
        "Alisa CPU, Wyoming TCP 10200, потоков Piper",
        threads,
    )
    run.main(engine)
