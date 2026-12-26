"""Единственная точка запуска образа: настройки Supervisor и локальный Wyoming."""

import json
import os
import asyncio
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


def main(engine=None, uri="tcp://0.0.0.0:10200", prepared=False):
    try:
        from settings import load
        os.environ["TTS_THREADS"] = str(load()["threads"])
    except SettingsError as exc:
        sys.exit(str(exc))

    from model_ready import mark_model_ready
    import cpu_threads

    experimental = os.getenv("PULSAR_EXPERIMENT_FRONTEND", "legacy")
    if experimental not in ("legacy", "gigaedge"):
        raise SettingsError("Unknown experimental frontend")
    cpu_threads.install()
    frontend = None
    if prepared:
        pass  # The gateway has already applied the one shared frontend.
    elif experimental == "gigaedge":
        from experiment_frontend import Frontend
        from gigaedge_models import prepare
        frontend = Frontend(prepare("tts", text_only=True) / "model")
    else:
        import latin_ru
        import stress_fix_ru
        import units_ru
        units_ru.install()
        stress_fix_ru.install()
        latin_ru.install()

    from wyoming.error import Error
    from wyoming.tts import Synthesize, SynthesizeStart
    from wyoming_piper import __main__ as server
    from wyoming_piper import handler as piper_handler

    if uri.startswith("unix://"):
        # The pinned Wyoming fork loads PiperVoice only on the first synthesis.
        # Mark immediately after all neural sessions (including the voice) exist.
        load_voice = piper_handler.PiperVoice.load
        def observed_load(*args, **kwargs):
            result = load_voice(*args, **kwargs)
            mark_model_ready(uri[len("unix://"):])
            return result
        piper_handler.PiperVoice.load = staticmethod(observed_load)

    voice = json.loads(Path(__file__).with_name("manifest.json").read_bytes())["id"]

    # У штатного find_voice имя может быть путём на диске. Проверяем его до
    # открытия JSON, заполнения кеша и попытки загрузить незнакомую модель.
    class LocalHandler(server.PiperEventHandler):
        async def _process_and_synthesize(self, sentence, synthesize_obj):
            if (frontend is not None and sentence.strip()
                    and sentence not in ("<PARAGRAPH_BREAK>", "<DIALOGUE_BREAK>")):
                # The existing Piper sentence-boundary and buffering machinery
                # is retained. Only text/accents are replaced in this experiment.
                prefix = "— " if sentence.lstrip().startswith(("—", "–")) else ""
                sentence = await asyncio.to_thread(frontend.normalize, sentence)
                if prefix and not sentence.lstrip().startswith(("—", "–")):
                    sentence = prefix + sentence
            return await super()._process_and_synthesize(sentence, synthesize_obj)

        async def _handle_synthesize(self, synthesize, *args, **kwargs):
            # Opt-in and used only with public test phrases in the isolated CI.
            if os.getenv("PULSAR_EXPERIMENT_TRACE") == "1" and kwargs.get("break_type") is None:
                with open("/tmp/pulsar-frontend-trace.jsonl", "a", encoding="utf-8") as trace:
                    trace.write(json.dumps(synthesize.text, ensure_ascii=False) + "\n")
            return await super()._handle_synthesize(synthesize, *args, **kwargs)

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
    if prepared or frontend is not None:
        sys.argv.extend(("--no-automatic-stress", "--no-normalization"))
    if os.getenv("DEBUG") == "1":
        sys.argv.append("--debug")
    # В контейнере Python — PID 1; docker stop должен завершать цикл asyncio.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        server.run()
    except KeyboardInterrupt:
        return
    finally:
        if frontend is not None:
            frontend.close()


if __name__ == "__main__":
    main()
