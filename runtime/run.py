"""Единственная точка запуска образа: настройки Supervisor и локальный Wyoming."""

import json
import os
import asyncio
import re
import signal
import sys
import time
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
        cfg = load()
        os.environ["TTS_THREADS"] = str(cfg["threads"])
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

    from wyoming.error import Error
    from wyoming.tts import Synthesize, SynthesizeChunk, SynthesizeStart
    if prepared:
        import logging
        # The shared frontend owns language resources. Piper's optional
        # normalizers and accentor are intentionally bypassed in this worker.
        class SharedFrontendFilter(logging.Filter):
            def filter(self, record):
                return record.levelno >= logging.WARNING or not any(
                    marker in record.getMessage() for marker in ('Normalizer:', 'Automatic stress is disabled'))
        logging.getLogger('wyoming_piper.__main__').addFilter(SharedFrontendFilter())
    from wyoming_piper import __main__ as server
    from wyoming_piper import handler as piper_handler

    if prepared:
        # Even if an updated Piper fork constructs optional helpers eagerly,
        # acoustic workers must not load a second copy of language resources.
        class DisabledFrontend:
            def __init__(self,*args,**kwargs): pass
            def __call__(self,*args,**kwargs):
                raise RuntimeError("Acoustic worker tried to run a second text frontend")
            normalize=__call__
        for module in (piper_handler,server):
            for name in ("RussianNormalizer","EnglishNormalizer"):
                if hasattr(module,name):setattr(module,name,DisabledFrontend)
        import silero_stress
        silero_stress.load_accentor=lambda *a,**k:DisabledFrontend()
        if hasattr(piper_handler,"load_accentor"):piper_handler.load_accentor=silero_stress.load_accentor

    if uri.startswith("unix://"):
        # The pinned Wyoming fork loads PiperVoice only on the first synthesis.
        # Mark immediately after all neural sessions (including the voice) exist.
        load_voice = piper_handler.PiperVoice.load
        from graph_cache import alisa_voice
        def observed_load(*args, **kwargs):
            if cfg.get('frontend_profile') == 'silero':
                kwargs['espeak_data_dir'] = '/opt/mitrokun/espeak-ng-data'
            started = time.monotonic()
            result = alisa_voice(piper_handler.PiperVoice, load_voice, *args, **kwargs)
            mark_model_ready(uri[len("unix://"):], started)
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
            # A leading pause emits PCM too, but never invokes the voice model.
            self._pulsar_alisa_speech = kwargs.get("break_type") is None
            # Opt-in and used only with public test phrases in the isolated CI.
            if os.getenv("PULSAR_EXPERIMENT_TRACE") == "1" and kwargs.get("break_type") is None:
                with open("/tmp/pulsar-frontend-trace.jsonl", "a", encoding="utf-8") as trace:
                    trace.write(json.dumps(synthesize.text, ensure_ascii=False) + "\n")
            return await super()._handle_synthesize(synthesize, *args, **kwargs)

        async def handle_event(self, event):
            if uri.startswith("unix://") and event.type == "pulsar-preload":
                from wyoming.event import Event
                # Populate the pinned fork's actual voice cache. The only
                # key is the bundled manifest ID, never a request parameter.
                if event.data or event.payload or self.is_streaming:
                    await self.write_event(Error(text="Invalid preload", code="invalid_preload").event())
                    return False
                try:
                    async with piper_handler._VOICE_LOCK:
                        if voice not in piper_handler._VOICES_CACHE:
                            model, config = piper_handler.find_voice(voice, self.cli_args.data_dir)
                            piper_handler._VOICES_CACHE[voice] = piper_handler.PiperVoice.load(
                                model, config, use_cuda=self.cli_args.use_cuda
                            )
                except Exception:
                    await self.write_event(Error(text="Voice load failed", code="preload_failed").event())
                    return False
                await self.write_event(Event(type="pulsar-ready"))
                return True
            if prepared and SynthesizeChunk.is_type(event.type) and self.is_streaming:
                # The shared frontend has already segmented and prepared this
                # sentence. A second boundary detector would wait for lookahead
                # the gateway intentionally withholds, deadlocking early PCM.
                sentence = SynthesizeChunk.from_event(event).text
                await self._process_and_synthesize(sentence, self._synthesize)
                await self._flush_buffer(self._synthesize)
                return True
            if Synthesize.is_type(event.type) or SynthesizeStart.is_type(event.type):
                choice = event.data.get("voice") or {}
                if not isinstance(choice, dict) or choice.get("name") not in (None, "", voice):
                    await self.write_event(
                        Error(text="Unknown voice", code="voice_not_found").event()
                    )
                    return True
            return await super().handle_event(event)

    from recognition import with_stt

    handler = with_stt(LocalHandler, engine)
    if uri.startswith("unix://"):
        from worker_memory import release, with_unload

        async def unload():
            async with piper_handler._VOICE_LOCK:
                piper_handler._VOICES_CACHE.clear()
                release()

        handler = with_unload(handler, uri[len("unix://"):], unload)
    server.PiperEventHandler = handler
    sys.argv[1:] = [
        "--uri",
        uri,
        "--data-dir",
        "/voice",
        "--download-dir",
        "/voice",
        "--voice",
        voice,
        "--max-cached-voices",
        "1",
    ]
    if not prepared: sys.argv.append("--yo")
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
