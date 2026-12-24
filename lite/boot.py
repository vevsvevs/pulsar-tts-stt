"""Prepare original resources from verified archives and enter Wyoming."""

import asyncio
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

import settings as config


def install():
    import assets
    import prepare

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
    cfg = config.load()
    tts = config.boolean(cfg, "tts", True)
    tts_idle = config.integer(cfg, "tts_idle", 0, 0, 1440)
    webui = config.boolean(cfg, "webui", False)
    if tts:
        import output_mode
        import run

        mode = output_mode.resolve_mode(cfg.get("mode", output_mode.ORIGINAL))
        if mode not in (output_mode.ORIGINAL, output_mode.RESAMPLE, output_mode.HYBRID):
            sys.exit(f"Неизвестный режим {mode!r}")
        threads = run.threads(Path("/data/options.json"), os.environ)
        os.environ["TTS_THREADS"] = str(threads)
        install()
        print(f"Активный режим звука [{mode}] · потоков {threads}")
    else:
        print("Pulsar TTS · выключен")

    import recognition
    from gateway import serve

    engine = recognition.configure(cfg)
    supervised = bool(os.environ.get("SUPERVISOR_TOKEN"))
    discover()
    asyncio.run(serve(tts, tts_idle, engine, webui, supervised))
