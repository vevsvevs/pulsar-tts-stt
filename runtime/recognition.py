"""Per-connection Wyoming input, shared lazy CPU recognizer."""

import asyncio
import logging
import os
import time
import diagnostics

import gigaam
import replacements
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.info import AsrModel, AsrProgram, Attribution, Info

NAME = "Pulsar STT Dev" if os.environ.get("PULSAR_CHANNEL") == "dev" else "Pulsar STT"
PCM_SECOND = 16000 * 2
WINDOW = 20 * PCM_SECOND


def split_point(pcm):
    """Quietest 200 ms between seconds 14 and 19. Keep at least a second."""
    import numpy as np

    start = 14 * PCM_SECOND
    frames = np.frombuffer(pcm, dtype="<i2", offset=start, count=5 * 16000)
    blocks = frames.reshape(-1, 3200).astype(np.float32)
    energy = np.sum(blocks * blocks, axis=1)
    # Prefer later pauses on a tie. Never skip or repeat PCM samples.
    block = len(energy) - 1 - int(np.argmin(energy[::-1]))
    return start + block * 6400 + 3200
LOG = logging.getLogger("pulsar.stt")


class Engine:
    def __init__(self, label, folder, threads, idle, rows=None, *, prepack=False):
        self.prepack = prepack
        self.loading = None
        self.correct = replacements.build(rows or [])
        self.label = label
        self.key = gigaam.MODELS[label]
        self.folder = folder
        self.threads = threads
        self.idle = idle
        self.lock = asyncio.Lock()
        self.timer = None
        self.model = None

    def describe(self, event):
        if not Info.is_type(event.type):
            return event
        info = Info.from_event(event)
        version = self.key.split("_", 1)[0].removeprefix("v")
        model = AsrModel(
            name=self.label,
            description=self.label + " INT8",
            version=version,
            installed=True,
            languages=["ru"],
            attribution=Attribution(
                name="GigaChat Team", url=("https://github.com/salute-developers/GigaAM" if version != "3" else "https://huggingface.co/istupakov/gigaam-v3-onnx")
            ),
        )
        info.asr = [
            AsrProgram(
                name=NAME,
                description=NAME,
                version=version,
                installed=True,
                attribution=Attribution(
                    name="Pulsar TTS/STT", url="https://github.com/vevsvevs/pulsar-tts-stt"
                ),
                models=[model],
                requires_external_vad=True,
            )
        ]
        return info.event()

    def unload(self):
        from worker_memory import release
        if self.timer:
            self.timer.cancel()
        self.timer = None
        self.model = None
        release()
        print(NAME, "· модель выгружена из памяти после простоя")

    async def suspend(self):
        # A dropped recording can leave a preload task without a client.
        if self.loading is not None:
            await asyncio.shield(self.loading)
        async with self.lock:
            self.unload()

    def reset_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.idle and self.model is not None and not self.lock.locked():
            self.timer = asyncio.get_running_loop().call_later(self.idle, self.unload)

    def start_recording(self):
        # The timer still runs if a client disconnects without AudioStop.
        if self.model is not None:
            self.reset_timer()
        elif self.loading is None:
            self.loading = asyncio.create_task(self.preload())

    async def preload(self):
        try:
            async with self.lock:
                if self.model is None:
                    await self.worker(self.load)
        except Exception as exc:
            LOG.error("Pulsar STT · сбой предварительной загрузки (%s), повтор при распознавании", diagnostics.code(exc))
        finally:
            self.loading = None
            self.reset_timer()

    @staticmethod
    async def worker(func, *args):
        # Keep the lock until the native call finishes even if the client leaves.
        task = asyncio.create_task(asyncio.to_thread(func, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    def load(self):
        if self.model is None:
            start = time.monotonic()
            self.model = gigaam.load(self.key, self.folder, self.threads, self.prepack)
            print(
                NAME,
                "· модель загружена в память ·",
                self.label,
                f"· {time.monotonic() - start:.3f} с",
            )

    def infer(self, pcm):
        import numpy as np

        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        audio *= 1 / 32768
        return self.model.recognize(audio, sample_rate=16000)

    def _timed_infer(self, pcm, queued):
        # Measure inside the worker thread. Neither executor scheduling nor
        # returning the result to the event loop is part of inference.
        started = ready = time.monotonic()
        if self.model is None:
            self.load()
            ready = time.monotonic()
        text = self.infer(pcm)
        return text, started - queued, ready - started, time.monotonic() - ready

    async def recognize(self, pcm, *, stats=None):
        if not pcm or not any(pcm):
            return ""
        start = queued = time.monotonic()
        if self.loading is not None:
            await asyncio.shield(self.loading)
            queued = time.monotonic()
        try:
            async with self.lock:
                self.reset_timer()
                text, wait, load, seconds = await self.worker(self._timed_infer, pcm, queued)
        finally:
            self.reset_timer()
        # Only the unfinished part of a shared preload delays this fragment.
        load_wait = queued - start + load
        if stats is not None:
            stats['stt_load_wait'] += load_wait
            stats['stt_queue'] += wait
            stats['recognition'] += seconds
            stats['parts'] += 1
            stats['longest'] = max(stats['longest'], seconds)
        elapsed = time.monotonic() - start
        if elapsed > 2 and not getattr(self, 'private_stats', False):
            duration = len(pcm) / PCM_SECOND
            diagnostics.emit(f'STT · аудио={duration:.2f} с · обработка фрагмента={elapsed:.3f} с'
                             f' · ожидание загрузки={load_wait:.3f} с · очередь={wait:.3f} с'
                             f' · распознавание={seconds:.3f} с · RTF={seconds/duration:.2f}')
        return text


def prepack_enabled(cfg):
    """Keep the saved preference, but pack only a permanently resident model."""
    return cfg.get("stt", False) and cfg.get("stt_idle", 0) == 0 and cfg.get("stt_prepack", False)


def configure(settings):
    enabled = settings.get("stt", False)
    label = settings.get("stt_model", gigaam.DEFAULT)
    label = gigaam.ALIASES.get(label, label)
    threads = settings.get("stt_threads", 2)
    mins = settings.get("stt_idle", 0)
    if (
        type(enabled) is not bool
        or type(threads) is not int
        or not 1 <= threads <= 16
        or type(mins) is not int
        or not 0 <= mins <= 1440
        or label not in gigaam.MODELS
    ):
        raise ValueError("Неверные параметры Pulsar STT")
    try:
        folder = gigaam.prepare(gigaam.MODELS[label], enabled, retain=True)
    except Exception as exc:  # noqa: BLE001 - optional downloads must not disable TTS
        previous = gigaam.cached() if enabled else None
        if previous is None:
            print(NAME, "· ошибка загрузки", type(exc).__name__, "· STT недоступен. Проверьте сеть и перезапустите приложение.")
            return None
        key, folder = previous
        label = next(name for name, value in gigaam.MODELS.items() if value == key)
        print(NAME, "· новая модель недоступна, используется проверенная", label)
    if not enabled:
        print(NAME, "· выключен")
        return None
    print(
        NAME,
        "·",
        label,
        "INT8 · потоков",
        threads,
        f"· выгрузка через {mins} мин" if mins else "· выгрузка отключена",
    )
    return Engine(label, folder, threads, mins * 60, settings.get("stt_replacements", []),
                  prepack=prepack_enabled(settings))


def with_stt(base, engine):
    class Handler(base):
        _stt_pcm = None
        _stt_context = None
        _stt_parts = None

        async def feed_audio(self, data):
            view = memoryview(data)
            while view:
                take = min(WINDOW - len(self._stt_pcm), len(view))
                self._stt_pcm.extend(view[:take])
                view = view[take:]
                if len(self._stt_pcm) == WINDOW:
                    end = split_point(self._stt_pcm)
                    part = await engine.recognize(self._stt_pcm[:end], stats=self._stats)
                    del self._stt_pcm[:end]
                    if part:
                        self._stt_parts.append(part.strip())


        async def write_event(self, event):
            await super().write_event(engine.describe(event) if engine else event)

        async def reject(self, code):
            self._stt_parts = None
            self._stt_pcm = None
            self._stt_context = None
            await self.write_event(Error(text=code, code=code).event())
            return False

        async def handle_event(self, event):
            if event.type == 'pulsar-preload' and getattr(engine, 'private_stats', False) is True:
                from wyoming.event import Event
                engine.start_recording()
                if engine.loading is not None:
                    await asyncio.shield(engine.loading)
                if engine.model is None:
                    return await self.reject('stt_preload_failed')
                await self.write_event(Event(type='pulsar-ready'))
                return False
            if Transcribe.is_type(event.type):
                if not engine:
                    return await self.reject("stt_disabled")
                request = Transcribe.from_event(event)
                if (request.language or "ru").replace("_", "-").split("-")[0].lower() != "ru":
                    return await self.reject("unsupported_language")
                if request.name and request.name != engine.label:
                    return await self.reject("unknown_model")
                self._stats = dict(recognition=0., parts=0, longest=0., stt_load_wait=0., stt_queue=0.)
                self._stt_parts = []
                self._stt_pcm = bytearray()
                self._stt_context = request.context
                return True
            if AudioStart.is_type(event.type) or AudioChunk.is_type(event.type):
                if self._stt_pcm is None:
                    return await self.reject("expected_transcribe")
                fmt = (
                    AudioStart.from_event(event)
                    if AudioStart.is_type(event.type)
                    else AudioChunk.from_event(event)
                )
                if (fmt.rate, fmt.width, fmt.channels) != (16000, 2, 1):
                    return await self.reject("expected_pcm16_mono_16000")
                if not self._stt_pcm:
                    engine.start_recording()
                if isinstance(fmt, AudioChunk):
                    try:
                        await self.feed_audio(fmt.audio)
                    except Exception as exc:
                        LOG.error("Ошибка обработки фрагмента Pulsar STT (%s)", diagnostics.code(exc))
                        return await self.reject("stt_failed")
                return True
            if AudioStop.is_type(event.type):
                if self._stt_pcm is None or len(self._stt_pcm) % 2:
                    return await self.reject("invalid_audio")
                pcm, self._stt_pcm = self._stt_pcm, None
                ctx, self._stt_context = self._stt_context, None
                try:
                    parts, self._stt_parts = self._stt_parts, None
                    parts.append((await engine.recognize(pcm, stats=self._stats)).strip())
                    text = engine.correct(" ".join(filter(None, parts)))
                except Exception as exc:
                    LOG.error("Ошибка Pulsar STT (%s)", diagnostics.code(exc))
                    return await self.reject("stt_failed")
                reply = Transcript(text=text, language="ru", context=ctx).event()
                if getattr(engine, 'private_stats', False) is True:
                    reply.data['_pulsar_stats'] = self._stats
                await self.write_event(reply)
                return True
            return await super().handle_event(event)

    return Handler
