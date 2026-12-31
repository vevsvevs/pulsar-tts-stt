"""Official GigaEdge VITS synthesis using a private, independently unloadable worker."""

import asyncio
import logging
import os
import re
import struct
import time

from gigaedge_native import Bridge
from gigaedge_models import VOICES
from worker import StartupReported

LOG = logging.getLogger("pulsar.gigaedge.tts")
MAX_TEXT = 64000


# Reserved status words of native/gigaedge/tts.cpp, never valid PCM sizes.
NATIVE_ERRORS = {
    0xffff0001: "CONFIG", 0xffff0002: "VOICE", 0xffff0003: "MODEL",
    0xffff0004: "SYMBOLS", 0xffff0005: "START", 0xffff0006: "INFERENCE",
    0xffff0007: "PCM", 0xffff0008: "STEP_LIMIT", 0xffff0009: "MEMORY",
    0xffff000a: "RESET", 0xffffffff: "NATIVE",
}


class SynthesisFailure(RuntimeError):
    """Only constructed with internal, fixed codes. No SDK or user strings."""


SAFE_CODES = frozenset(NATIVE_ERRORS.values()) | {
    "HANDSHAKE", "WORD_LIMIT", "INVALID_SIZE", "DURATION_LIMIT", "NO_AUDIO"
}


def classify(exc):
    if isinstance(exc, SynthesisFailure) and exc.args and exc.args[0] in SAFE_CODES:
        return exc.args[0]
    if isinstance(exc, TimeoutError):
        return "TIMEOUT"
    if isinstance(exc, asyncio.IncompleteReadError):
        return "TRUNCATED"
    if isinstance(exc, MemoryError):
        return "MEMORY"
    if isinstance(exc, FileNotFoundError):
        return "MISSING_FILE"
    if isinstance(exc, OSError):
        return "IO"
    return "FAILED"


def check_status(value):
    if value in NATIVE_ERRORS:
        raise SynthesisFailure(NATIVE_ERRORS[value])


class SpeechBridge(Bridge):
    supports_suspend = False

    async def handshake(self):
        value = await self.read_u32(180)
        check_status(value)
        # A pre-upgrade native bridge returns only the sample rate.
        self.supports_suspend = (self.args[:1] in (('--shared',), ('--acoustic',))
                                 and value == (self.expected_ready | (1 << 30)))
        if not self.supports_suspend and (value != self.expected_ready or self.args[:1] == ('--acoustic',)):
            # An old --acoustic executable uses the incomplete experimental
            # formatter. Never mix that executable with a new prepared profile.
            raise SynthesisFailure("HANDSHAKE")


class Engine:
    def __init__(self, model, threads, label, prepared=False, *, segmented=False):
        self.voice, self.speaker = VOICES[label]
        self.prepared = prepared
        self.segmented = segmented
        self.threads = int(threads)
        args = ("--acoustic", model, threads) if prepared else (model, threads)
        env = dict(os.environ, PULSAR_SDK_IDLE='1') if prepared else None
        self.bridge = SpeechBridge("/usr/local/bin/pulsar-gigaedge-tts", args, 24000, env=env)

    async def acoustic_control(self, op):
        async with self.bridge.lock:
            if self.bridge.process is None or self.bridge.process.returncode is not None:
                if op == 6:
                    await self.bridge.open()
                return
            try:
                await self.bridge.send(struct.pack("<II", 0, op))
                value = await self.bridge.read_u32(180)
                check_status(value)
                if value:
                    raise SynthesisFailure("RESET")
            except BaseException:
                await self.bridge.close()
                raise

    async def speak(self, data, send, speaker=None):
        from wyoming.audio import AudioStart, AudioStop
        await send(AudioStart(rate=24000, width=2, channels=1).event())
        await self.pcm(data, send, speaker)
        await send(AudioStop().event())

    async def pcm(self, data, send, speaker=None):
        from wyoming.audio import AudioChunk
        if len(data) > MAX_TEXT:
            raise ValueError("Text too long")
        if not data.strip() or not any(c.isalnum() for c in data.decode('utf-8')):
            return
        async with self.bridge.lock:
            stage, total, begin = "open", 0, time.monotonic()
            try:
                await self.bridge.open()
                stage = "segment"
                # The native SDK uses +vowel for an explicit stress. Convert
                # only this representation, including in the full SDK path.
                from experiment_frontend import sdk_spelling
                marked = sdk_spelling(data.decode('utf-8'))
                # The SDK now owns sentence limits and inter-sentence pauses
                # for both raw and externally prepared text.
                utterance = marked.encode('utf-8')
                if len(utterance) > MAX_TEXT:
                    raise ValueError('Text too long')
                # The output writer owns one accumulator per audio stream,
                # including segmented requests. No text crosses in statistics.
                stats = getattr(getattr(send, '__self__', None), '_pulsar_audio', None)
                async with asyncio.timeout(240):
                    started = time.monotonic()
                    if isinstance(stats, dict) and not stats.get('first'):
                        stats['synth_started'] = started
                    before_segment = total
                    sending = 0.
                    stage = "send"
                    await self.bridge.send(struct.pack("<II", len(utterance), self.speaker if speaker is None else speaker) + utterance)
                    while True:
                        stage = "header"
                        n = await self.bridge.read_u32()
                        check_status(n)
                        if not n:
                            break
                        if n > 480000 or n % 2:
                            raise SynthesisFailure("INVALID_SIZE")
                        if total + n > 24000 * 2 * 600:
                            raise SynthesisFailure("DURATION_LIMIT")
                        stage = "payload"
                        pcm = await self.bridge.read_exact(n)
                        stage = "output"
                        before = time.monotonic()
                        await send(AudioChunk(rate=24000, width=2, channels=1, audio=pcm).event())
                        sending += time.monotonic() - before
                        total += n
                    if isinstance(stats, dict):
                        seconds = time.monotonic() - started - sending
                        duration = (total - before_segment) / 48000
                        stats['segments'] += 1
                        stats['synth'] += seconds
                        rtf = seconds / duration if duration else 0
                        if rtf > stats['slowest']:
                            stats['slowest'], stats['slowest_id'] = rtf, stats['segments']
                        letters = sum(c.isalpha() for c in utterance.decode('utf-8'))
                        ratio = duration / max(1.8, .25 * letters)
                        if ratio > stats['stretch']:
                            stats['stretch'], stats['stretch_id'] = ratio, stats['segments']
                            stats['raw_seconds'] = duration
                if not total:
                    raise SynthesisFailure("NO_AUDIO")
            except BaseException as exc:
                await self.bridge.close()
                if not isinstance(exc, Exception) or (stage == "output" and isinstance(exc, ConnectionError)):
                    raise
                LOG.error("GigaEdge TTS · этап=%s · код=%s · потоков=%d · выдано=%d мс · время=%.2f с",
                          stage, classify(exc), self.threads, total // 48, time.monotonic() - begin)
                raise SynthesisFailure("REPORTED") from None


def handler_factory(engine):
    # Keep Wyoming off the critical path before the native SDK starts.
    from wyoming.audio import AudioStart, AudioStop
    from wyoming.error import Error
    from wyoming.server import AsyncEventHandler
    from wyoming.tts import Synthesize, SynthesizeStart, SynthesizeChunk, SynthesizeStop, SynthesizeStopped

    speakers = {name: speaker for name, speaker in VOICES.values() if speaker is not None}

    class Handler(AsyncEventHandler):
        buffered = None
        total = 0

        def speaker_for(self, event):
            voice = event.data.get("voice") or {}
            if (not isinstance(voice, dict) or voice.get("name") not in (None, "", *speakers) or
                    voice.get("speaker") not in (None, "") or
                    voice.get("language") not in (None, "", "ru", "ru_RU", "ru-RU") or
                    event.data.get("text_format") not in (None, "text")):
                raise ValueError("unsupported_voice_or_format")
            return speakers.get(voice.get("name"), engine.speaker)

        async def fail(self, code):
            self.buffered = None
            await self.write_event(Error(code=code, text=code).event())
            return False

        async def handle_event(self, event):
            try:
                if Synthesize.is_type(event.type):
                    if self.buffered is not None:
                        # During streaming Home Assistant sends the assembled
                        # Synthesize event for backwards compatibility before
                        # SynthesizeStop. Chunks were already consumed.
                        # A client sending only the final text still gets one
                        # synthesis when it closes the stream.
                        if self.total == 0:
                            self.buffered = Synthesize.from_event(event).text
                            self.total = len(self.buffered.encode("utf-8"))
                            if self.total > MAX_TEXT:
                                return await self.fail("text_too_long")
                        return True
                    speaker = self.speaker_for(event)
                    data = Synthesize.from_event(event).text.encode("utf-8")
                    await engine.speak(data, self.write_event, speaker)
                    return True
                if SynthesizeStart.is_type(event.type):
                    self.speaker = self.speaker_for(event)
                    self.buffered = ""
                    self.total = 0
                    await self.write_event(AudioStart(rate=24000, width=2, channels=1).event())
                    return True
                if SynthesizeChunk.is_type(event.type) and self.buffered is not None:
                    text = SynthesizeChunk.from_event(event).text
                    self.total += len(text.encode("utf-8"))
                    if self.total > MAX_TEXT:
                        return await self.fail("text_too_long")
                    if engine.prepared or getattr(engine, 'segmented', False):
                        # One complete segment from the gateway.
                        # Do not wait for punctuation which a normalizer may remove.
                        await engine.pcm(text.encode('utf-8'), self.write_event, self.speaker)
                        return True
                    self.buffered += text
                    # Emit complete sentences while the assistant generates
                    # the rest. A single audio envelope spans all sentences.
                    parts = re.split(r"(?<=[.!?…])\s+", self.buffered)
                    self.buffered = parts.pop()
                    for part in parts:
                        await engine.pcm(part.encode("utf-8"), self.write_event, self.speaker)
                    return True
                if SynthesizeStop.is_type(event.type) and self.buffered is not None:
                    data, self.buffered = self.buffered.encode("utf-8"), None
                    await engine.pcm(data, self.write_event, self.speaker)
                    await self.write_event(AudioStop().event())
                    await self.write_event(SynthesizeStopped().event())
                    return True
                return await self.fail("unexpected_event")
            except ConnectionError:
                # The gateway went away. A retry could duplicate a partial response.
                return False
            except ValueError:
                return await self.fail("unsupported_voice_or_format")
            except Exception as exc:
                if not isinstance(exc, SynthesisFailure):
                    LOG.error("GigaEdge TTS · этап=wyoming · код=%s", classify(exc))
                return await self.fail("tts_failed")
    return Handler


async def serve(socket, model, threads, label, prepared=False, *, segmented=False, started=None, fallback=None):
    from wyoming.server import AsyncServer
    engine = Engine(model, threads, label, prepared=prepared, segmented=segmented)
    try:
        try:
            if started is not None:
                engine.bridge.process = started
                await engine.bridge.handshake()
            else:
                await engine.bridge.open()
        except Exception as exc:
            await engine.bridge.close()
            if fallback is None or fallback == model:
                raise
            # No request has been accepted yet. A rejected cache is safe to retry.
            LOG.warning("GigaEdge TTS · кэш отклонён (%s), загружаю штатные графы", classify(exc))
            engine = Engine(fallback, threads, label, prepared=prepared, segmented=segmented)
            await engine.bridge.open()
    except Exception as exc:
        LOG.error("GigaEdge TTS · этап=open · код=%s · потоков=%d", classify(exc), engine.threads)
        raise SystemExit(StartupReported.exit_code) from None
    try:
        handler = handler_factory(engine)
        if prepared:
            from worker_memory import with_unload
            handler = with_unload(handler, socket, lambda: engine.acoustic_control(5),
                                  resume=lambda: engine.acoustic_control(6))
        await AsyncServer.from_uri("unix://" + socket).run(handler)
    finally:
        await engine.bridge.close()
