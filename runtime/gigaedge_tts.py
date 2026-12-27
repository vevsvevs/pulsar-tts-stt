"""Official GigaEdge VITS synthesis using a private, independently unloadable worker."""

import asyncio
import logging
import re
import struct

from gigaedge_native import Bridge
from gigaedge_models import VOICES
from wyoming.audio import AudioStart, AudioChunk, AudioStop
from wyoming.error import Error
from wyoming.server import AsyncEventHandler, AsyncServer
from wyoming.tts import Synthesize, SynthesizeStart, SynthesizeChunk, SynthesizeStop, SynthesizeStopped

LOG = logging.getLogger("pulsar.gigaedge.tts")
MAX_TEXT = 64000


class Engine:
    def __init__(self, model, threads, label, prepared=False):
        self.voice, self.speaker = VOICES[label]
        self.prepared = prepared
        args = ("--acoustic", model, threads) if prepared else (model, threads)
        self.bridge = Bridge("/usr/local/bin/pulsar-gigaedge-tts", args, 24000)

    async def speak(self, data, send, speaker=None):
        await send(AudioStart(rate=24000, width=2, channels=1).event())
        await self.pcm(data, send, speaker)
        await send(AudioStop().event())

    async def pcm(self, data, send, speaker=None):
        if len(data) > MAX_TEXT:
            raise ValueError("Text too long")
        if not data.strip():
            return
        async with self.bridge.lock:
            try:
                await self.bridge.open()
                total = 0
                utterances = [data]
                if self.prepared:
                    from experiment_frontend import sdk_spelling
                    # Bound positions for the Giga acoustic model; do not
                    # split inside a word or run linguistic inference again.
                    utterances = []
                    for sentence in re.split(r"(?<=[.!?…])\s+", sdk_spelling(data.decode('utf-8'))):
                        part = ""
                        for word in sentence.split():
                            if len(part) + len(word) + 1 > 260 and part:
                                utterances.append(part.encode()); part = ""
                            if len(word) > 260:
                                raise ValueError("Prepared word too long")
                            part = (part + " " + word).strip()
                        if part: utterances.append(part.encode())
                async with asyncio.timeout(240):
                    for utterance in utterances:
                        await self.bridge.send(struct.pack("<II", len(utterance), self.speaker if speaker is None else speaker) + utterance)
                        while n := await self.bridge.read_u32():
                            if n > 480000 or n % 2:
                                raise RuntimeError("Native synthesis failed")
                            total += n
                            if total > 24000 * 2 * 600:
                                raise RuntimeError("Native synthesis limit")
                            pcm = await self.bridge.read_exact(n)
                            await send(AudioChunk(rate=24000, width=2, channels=1, audio=pcm).event())
                if not total and data.strip():
                    raise RuntimeError("No audio returned")
            except BaseException:
                await self.bridge.close()
                raise


def handler_factory(engine):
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
                    if engine.prepared:
                        # One complete, already-prepared segment from gateway.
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
            except ValueError:
                return await self.fail("unsupported_voice_or_format")
            except Exception as exc:
                LOG.error("GigaEdge TTS failed: %s", type(exc).__name__)
                return await self.fail("tts_failed")
    return Handler


async def serve(socket, model, threads, label, prepared=False):
    engine = Engine(model, threads, label, prepared=prepared)
    await engine.bridge.open()
    try:
        await AsyncServer.from_uri("unix://" + socket).run(handler_factory(engine))
    finally:
        await engine.bridge.close()

