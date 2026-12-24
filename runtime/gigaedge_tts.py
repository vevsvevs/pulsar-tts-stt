"""Official GigaEdge VITS synthesis using a private, independently unloadable worker."""

import asyncio
import logging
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
    def __init__(self, model, threads, label):
        self.voice, self.speaker = VOICES[label]
        self.bridge = Bridge("/usr/local/bin/pulsar-gigaedge-tts", (model, threads), 24000)

    async def speak(self, data, send):
        if len(data) > MAX_TEXT:
            raise ValueError("Text too long")
        async with self.bridge.lock:
            try:
                await self.bridge.open()
                await self.bridge.send(struct.pack("<II", len(data), self.speaker) + data)
                await send(AudioStart(rate=24000, width=2, channels=1).event())
                total = 0
                async with asyncio.timeout(240):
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
                await send(AudioStop().event())
            except BaseException:
                await self.bridge.close()
                raise


def handler_factory(engine):
    class Handler(AsyncEventHandler):
        buffered = None

        def validate(self, event):
            voice = event.data.get("voice") or {}
            return (isinstance(voice, dict) and voice.get("name") in (None, "", engine.voice) and
                    voice.get("speaker") in (None, "") and
                    voice.get("language") in (None, "", "ru", "ru_RU", "ru-RU") and
                    event.data.get("text_format") in (None, "text"))

        async def fail(self, code):
            self.buffered = None
            await self.write_event(Error(code=code, text=code).event())
            return False

        async def handle_event(self, event):
            try:
                if Synthesize.is_type(event.type):
                    if not self.validate(event):
                        return await self.fail("unsupported_voice_or_format")
                    data = Synthesize.from_event(event).text.encode("utf-8")
                    await engine.speak(data, self.write_event)
                    return True
                if SynthesizeStart.is_type(event.type):
                    if not self.validate(event):
                        return await self.fail("unsupported_voice_or_format")
                    self.buffered = bytearray()
                    return True
                if SynthesizeChunk.is_type(event.type) and self.buffered is not None:
                    self.buffered.extend(SynthesizeChunk.from_event(event).text.encode("utf-8"))
                    if len(self.buffered) > MAX_TEXT:
                        return await self.fail("text_too_long")
                    return True
                if SynthesizeStop.is_type(event.type) and self.buffered is not None:
                    data, self.buffered = bytes(self.buffered), None
                    await engine.speak(data, self.write_event)
                    await self.write_event(SynthesizeStopped().event())
                    return True
                return await self.fail("unexpected_event")
            except Exception as exc:
                LOG.error("GigaEdge TTS failed: %s", type(exc).__name__)
                return await self.fail("tts_failed")
    return Handler


async def serve(socket, model, threads, label):
    engine = Engine(model, threads, label)
    await engine.bridge.open()
    try:
        await AsyncServer.from_uri("unix://" + socket).run(handler_factory(engine))
    finally:
        await engine.bridge.close()

