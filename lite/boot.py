"""Prepare original resources from verified archives and enter Wyoming."""

import asyncio
import fcntl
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
    # The gateway may open the shared frontend and an acoustic worker together.
    with open("/tmp/pulsar-alisa-install.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if Path("/tmp/pulsar-alisa-ready").is_file(): return
        _install()

def install_frontend():
    """Only verified language sources, no Alisa acoustic files."""
    with open("/tmp/pulsar-alisa-install.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if Path("/tmp/pulsar-frontend-ready").is_file() or Path("/tmp/pulsar-alisa-ready").is_file():
            return
        import assets
        import prepare
        cache=Path("/data/assets-v1")
        cache.mkdir(parents=True,exist_ok=True)
        for i,pin in enumerate((assets.PINS['normalizer'],assets.PINS['previous']['normalizer'])):
            try:
                rev=pin['rev']
                overlay=assets.obtain(cache,"sources/mitrokun.tar.gz",
                    "https://codeload.github.com/mitrokun/espeak-ng-data/tar.gz/"+rev,pin['sha'],i==0)
                with tempfile.TemporaryDirectory() as tmp:
                    dst=Path(tmp)/"wyoming_piper"
                    prepare.fork_files(dst,{f"wyoming_piper_accent/2.0+/{n}":n for n in prepare.FORK},
                                       revision=rev,archive_path=overlay)
                    shutil.copyfile(prepare.CONFIG/"user.txt",dst/"user.txt")
                    (dst/"voices.json").write_text(json.dumps({}))
                    shutil.copytree(dst,Path(sysconfig.get_path("purelib"))/"wyoming_piper",dirs_exist_ok=True)
                Path("/tmp/pulsar-frontend-ready").touch()
                return
            except (OSError,ValueError,KeyError):
                if i:raise
                print("Pulsar · повтор с прежними проверенными языковыми ресурсами",flush=True)


def _install():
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
    Path("/tmp/pulsar-frontend-ready").touch()


async def start(cfg, token, control, restart):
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
        threads = cfg["threads"]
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
    await serve(tts, tts_idle, engine, bool(token), tts_model, conversation,
                supervisor_token=token, ha_env=ha_env, conversation_peer=conversation_peer,
                control=control, restart=restart)


async def main(token):
    from web_settings import SettingsControl
    from gateway import serve
    restart = asyncio.Event()
    error = None
    try:
        cfg = config.load()
    except config.SettingsError as exc:
        cfg = dict(config.DEFAULTS)
        error = str(exc)
    control = SettingsControl(cfg, bool(token), restart, error=error)
    if error is None:
        try:
            await start(cfg, token, control, restart)
        except Exception as exc:
            # Settings and status remain accessible after a failed resource
            # installation. Don't expose credentials/exception payloads.
            control.error = "Не удалось запустить движки (" + type(exc).__name__ + "). Проверьте сеть и журнал приложения."
            print("Pulsar · ошибка запуска", type(exc).__name__, flush=True)
    if control.error is not None and not restart.is_set():
        # No discovery when the engines have not started; avoid replacing a
        # previously valid HA entry by an empty advertisement.
        await serve(False, 0, None, bool(token), control=control, restart=restart)
    return restart.is_set()


if __name__ == "__main__":
    os.environ.setdefault("TTS_THREADS", "1")
    token = os.environ.pop("SUPERVISOR_TOKEN", None)
    if asyncio.run(main(token)):
        # Restart the entire application without Docker privileges, not just
        # the page or a worker. Supervisor/standalone transport stays intact.
        env = dict(os.environ)
        if token: env["SUPERVISOR_TOKEN"] = token
        os.execve(sys.executable, [sys.executable, __file__], env)
