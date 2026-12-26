"""Prepare original resources from verified archives and enter Wyoming."""

import asyncio
import json
import os
import shutil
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


if __name__ == "__main__":
    os.environ.setdefault("TTS_THREADS", "1")
    cfg = config.load()
    tts = config.boolean(cfg, "tts", True)
    tts_idle = config.integer(cfg, "tts_idle", 0, 0, 1440)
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
    ha_env, conversation_peer = {}, None
    token = os.environ.pop("SUPERVISOR_TOKEN", None)
    # Only explicitly configured credentials may enter a conversation worker.
    os.environ.pop("PULSAR_HA_URL", None)
    os.environ.pop("PULSAR_HA_TOKEN", None)
    if config.boolean(cfg, "conversation", False):
        from gigaedge_conversation import BINARY
        from ha_assist import ConnectionNotConfigured, connection_settings
        count = config.integer(cfg, "conversation_threads", 2, 1, 16)
        idle = config.integer(cfg, "conversation_idle", 1, 0, 1440)
        try:
            ha_env, conversation_peer = connection_settings(cfg, token)
            if not Path(BINARY).is_file():
                raise FileNotFoundError("GigaEdge Conversation binary")
            folder = prepare_gigaedge("function_calling")
            conversation = (str(folder), count, idle*60)
        except ConnectionNotConfigured:
            print("Pulsar Conversation · подключение к Home Assistant не настроено")
        except Exception as exc:
            # This optional feature must not prevent TTS/STT startup. Never
            # log exceptions that might contain the configured URL or token.
            ha_env, conversation_peer = {}, None
            print("Pulsar Conversation · недоступен: проверьте подключение к Home Assistant, права токена и безопасный доступ Wyoming", type(exc).__name__)
    else:
        print("Pulsar Conversation · выключен")

    import recognition
    from gateway import serve

    engine = recognition.configure(cfg)
    asyncio.run(serve(tts, tts_idle, engine, bool(token), tts_model, conversation,
                      supervisor_token=token, ha_env=ha_env, conversation_peer=conversation_peer))
