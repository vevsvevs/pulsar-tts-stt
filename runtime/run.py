"""Единственная точка запуска образа: настройки Supervisor и локальный Wyoming."""

import json
import os
import re
import signal
import sys
from collections.abc import Mapping
from pathlib import Path


class SettingsError(ValueError):
    pass


def threads(path: Path, env: Mapping[str, str]) -> int:
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        settings = {}
    except (OSError, ValueError) as exc:
        raise SettingsError(f"Не удалось прочитать {path}: {exc}") from exc
    if not isinstance(settings, dict):
        raise SettingsError(f"{path}: ожидается объект JSON")
    if "threads" in settings:
        value = settings["threads"]
        if type(value) is int and 1 <= value <= 16:
            return value
        raise SettingsError(f"{path}: threads должно быть целым числом от 1 до 16")
    value = env.get("TTS_THREADS", "2")
    if not re.fullmatch(r"[1-9]|1[0-6]", value):
        raise SettingsError("TTS_THREADS должно быть целым числом от 1 до 16")
    return int(value)


def main(engine=None, uri="tcp://0.0.0.0:10200"):
    try:
        os.environ["TTS_THREADS"] = str(threads(Path("/data/options.json"), os.environ))
    except SettingsError as exc:
        sys.exit(str(exc))

    import cpu_threads
    import latin_ru
    import stress_fix_ru
    import units_ru

    cpu_threads.install()
    units_ru.install()
    stress_fix_ru.install()
    latin_ru.install()

    from wyoming.error import Error
    from wyoming.tts import Synthesize, SynthesizeStart
    from wyoming_piper import __main__ as server

    voice = json.loads(Path(__file__).with_name("manifest.json").read_bytes())["id"]

    # У штатного find_voice имя может быть путём на диске. Проверяем его до
    # открытия JSON, заполнения кеша и попытки загрузить незнакомую модель.
    class LocalHandler(server.PiperEventHandler):
        async def handle_event(self, event):
            if Synthesize.is_type(event.type) or SynthesizeStart.is_type(event.type):
                choice = event.data.get("voice") or {}
                if not isinstance(choice, dict) or choice.get("name") not in (None, "", voice):
                    await self.write_event(
                        Error(text="Unknown voice", code="voice_not_found").event()
                    )
                    return True
            return await super().handle_event(event)

    from recognition import with_stt

    server.PiperEventHandler = with_stt(LocalHandler, engine)
    sys.argv[1:] = [
        "--uri",
        uri,
        "--data-dir",
        "/voice",
        "--download-dir",
        "/voice",
        "--voice",
        voice,
        "--yo",
        "--max-cached-voices",
        "1",
    ]
    if os.getenv("DEBUG") == "1":
        sys.argv.append("--debug")
    # В контейнере Python — PID 1; docker stop должен завершать цикл asyncio.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        server.run()
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
