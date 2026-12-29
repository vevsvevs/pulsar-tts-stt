"""Shared Wyoming output stage for 22050 and 24000 Hz speech."""

import os
import time

ORIGINAL = "Оригинал"
RESAMPLE = "Пересчёт · 48 000 Гц"
NAME = "Pulsar TTS Dev" if os.getenv("PULSAR_CHANNEL") == "dev" else "Pulsar TTS"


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


def activate(mode, threads=1, *, private=False):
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
        # Counters exist only inside the private worker. The gateway consumes
        # them at AudioStop and never forwards them to Wyoming clients.
        stats = getattr(self, '_pulsar_audio', None)
        async def resample(blocks):
            started = time.monotonic()
            for data in blocks:
                if stats is not None:
                    stats['convert'] += time.monotonic() - started
                await send(self, AudioChunk(rate=48000, width=2, channels=1, audio=data).event())
                started = time.monotonic()
            if stats is not None:
                stats['convert'] += time.monotonic() - started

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
            if private:
                self._pulsar_audio = dict(rate=fmt.rate, samples=0, convert=0., raw_gap=0.,
                                          first=0., last=0., synth=0., segments=0, slowest=0.,
                                          slowest_id=0, stretch=0., stretch_id=0, raw_seconds=0.)
            if convert:
                self._pulsar_stream24 = Stream24() if fmt.rate == 24000 else None
                fmt.rate = 48000
                event = fmt.event()
        elif AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            if chunk.rate != getattr(self, "_pulsar_source_rate", chunk.rate) or (chunk.width, chunk.channels) != (2, 1):
                raise ValueError("Inconsistent TTS audio format")
            if stats is not None and chunk.audio:
                now = time.monotonic()
                stats['first'] = stats['first'] or now
                if stats['last']:
                    stats['raw_gap'] = max(stats['raw_gap'], now - stats['last'])
                stats['last'] = now
                stats['samples'] += len(chunk.audio) // 2
            if convert:
                stream = getattr(self, "_pulsar_stream24", None)
                await resample(stream.push(chunk.audio) if stream else convert(chunk.audio, chunk.rate))
                return
        elif AudioStop.is_type(event.type) or event.type == "error":
            stream = getattr(self, "_pulsar_stream24", None)
            self._pulsar_stream24 = None
            if stream and AudioStop.is_type(event.type):
                await resample(stream.push(final=True))
            if stats is not None:
                self._pulsar_audio = None
                if AudioStop.is_type(event.type):
                    event.data = dict(event.data or {}, _pulsar_stats=stats)
        await send(self, event)
        # Piper opens the audio stream after voice loading and its warm-up,
        # immediately before processing the first sentence. GigaEdge opens
        # it before receiving text and timestamps the SDK call separately.
        if private and AudioStart.is_type(event.type) and getattr(self, '_pulsar_alisa_speech', False):
            self._pulsar_audio['synth_started'] = time.monotonic()

    AsyncEventHandler.write_event = write_event
    print(f"Активный режим звука [{mode}]")
