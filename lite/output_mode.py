"""Shared Wyoming output stage for 22050 and 24000 Hz speech."""

import os

ORIGINAL = "Оригинал"
RESAMPLE = "Пересчёт · 48 000 Гц"
NAME = "Pulsar TTS Beta" if os.getenv("PULSAR_CHANNEL") == "beta" else "Pulsar TTS"


def resolve_mode(mode):
    aliases = {
        "native": ORIGINAL,
        "original": ORIGINAL,
        "Оригинал · 22 050 Гц": ORIGINAL,
        "resample48": RESAMPLE,
        # Docker configurations from earlier releases: migrate to plain resampling.
        "hybrid": RESAMPLE,
        "flashsr48": RESAMPLE,
        "Гибрид FlashSR · 48 000 Гц": RESAMPLE,
        "Пересчёт без нейросети · 48 000 Гц": RESAMPLE,
    }
    return aliases.get(mode, mode)


def activate(mode, threads=1):
    from wyoming.audio import AudioChunk, AudioStart, AudioStop
    from wyoming.info import Info
    from wyoming.server import AsyncEventHandler

    mode = resolve_mode(mode)
    if mode == RESAMPLE:
        from resampler import Stream24, convert
    elif mode == ORIGINAL:
        convert = None
    else:
        raise ValueError(f"Неизвестный режим {mode!r}")
    send = AsyncEventHandler.write_event

    async def write_event(self, event):
        async def emit(data):
            await send(self, AudioChunk(rate=48000, width=2, channels=1, audio=data).event())

        if Info.is_type(event.type):
            info = Info.from_event(event)
            for program in info.tts:
                program.name = NAME
                program.description = NAME
                for voice in program.voices:
                    voice.description = "Alisa"
            event = info.event()
        elif AudioStart.is_type(event.type):
            fmt = AudioStart.from_event(event)
            if fmt.rate not in (22050, 24000) or (fmt.width, fmt.channels) != (2, 1):
                raise ValueError("Expected TTS PCM16 mono at 22050 or 24000 Hz")
            self._pulsar_source_rate = fmt.rate
            if convert:
                self._pulsar_stream24 = Stream24() if fmt.rate == 24000 else None
                fmt.rate = 48000
                event = fmt.event()
        elif convert and AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            if chunk.rate != getattr(self, "_pulsar_source_rate", chunk.rate) or (chunk.width, chunk.channels) != (2, 1):
                raise ValueError("Inconsistent TTS audio format")
            stream = getattr(self, "_pulsar_stream24", None)
            for data in (stream.push(chunk.audio) if stream else convert(chunk.audio, chunk.rate)):
                await emit(data)
            return
        elif convert and (AudioStop.is_type(event.type) or event.type == "error"):
            stream = getattr(self, "_pulsar_stream24", None)
            self._pulsar_stream24 = None
            if stream and AudioStop.is_type(event.type):
                for data in stream.push(final=True):
                    await emit(data)
        await send(self, event)

    AsyncEventHandler.write_event = write_event
    print(f"Активный режим звука [{mode}]")
