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
    Path("/tmp/pulsar-alisa-ready").touch()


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
    from gigaedge_models import prepare as prepare_gigaedge, voice
    tts_model = voice(cfg.get("tts_model", "Alisa"))
    if tts:
        import output_mode
        import run

        mode = output_mode.resolve_mode(cfg.get("mode", output_mode.ORIGINAL))
        if mode not in (output_mode.ORIGINAL, output_mode.RESAMPLE):
            sys.exit(f"Неизвестный режим {mode!r}")
        threads = run.threads(Path("/data/options.json"), os.environ)
        os.environ["TTS_THREADS"] = str(threads)
        # Keep the existing default Alisa resources available offline. An
        # alternate Docker default can defer this until Alisa is requested.
        if tts_model == "Alisa":
            install()
        print(f"Активный режим звука [{mode}] · потоков {threads}")
        print("Голоса TTS: Alisa, GigaEdge · женский, GigaEdge · мужской")
    else:
        print("Pulsar TTS · выключен")

    conversation = None
    if config.boolean(cfg, "conversation", False):
        from gigaedge_conversation import BINARY
        from ha_assist import credential, check_private_port
        count = config.integer(cfg, "conversation_threads", 2, 1, 16)
        idle = config.integer(cfg, "conversation_idle", 1, 0, 1440)
        try:
            check_private_port(credential())
            if not Path(BINARY).is_file():
                raise FileNotFoundError("GigaEdge Conversation binary")
            folder = prepare_gigaedge("function_calling")
            conversation = (str(folder), count, idle*60)
        except (OSError, ValueError, EOFError, KeyError, http.client.HTTPException) as exc:
            print("Pulsar Conversation · недоступен: проверьте Supervisor и отключите внешний порт Wyoming", type(exc).__name__)
    else:
        print("Pulsar Conversation · выключен")

    import recognition
    from gateway import serve

    engine = recognition.configure(cfg)
    token = os.environ.get("SUPERVISOR_TOKEN")
    supervised = bool(token)
    discover()
    asyncio.run(serve(tts, tts_idle, engine, webui, supervised, tts_model, conversation,
                      supervisor_token=token if conversation else None))
