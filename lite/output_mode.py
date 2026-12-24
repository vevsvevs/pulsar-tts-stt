"""Shared Wyoming output stage for 22050 and 24000 Hz speech."""

import os

ORIGINAL = "Оригинал"
RESAMPLE = "Пересчёт · 48 000 Гц"
HYBRID = "Гибрид FlashSR · 48 000 Гц"
NAME = "Pulsar TTS Beta" if os.getenv("PULSAR_CHANNEL") == "beta" else "Pulsar TTS"


PACKET_BYTES = 4800 * 2  # 100 ms, PCM16 mono


def resolve_mode(mode):
    aliases = {
        "native": ORIGINAL,
        "original": ORIGINAL,
        "Оригинал · 22 050 Гц": ORIGINAL,
        "resample48": RESAMPLE,
        "hybrid": HYBRID,
        "flashsr48": HYBRID,
        "Пересчёт без нейросети · 48 000 Гц": RESAMPLE,
    }
    return aliases.get(mode, mode)


def activate(mode, threads=1):
    from wyoming.audio import AudioChunk, AudioStart
    from wyoming.info import Info
    from wyoming.server import AsyncEventHandler

    mode = resolve_mode(mode)
    if mode == RESAMPLE:
        from resampler import convert
    elif mode == HYBRID:
        from flashsr import Enhancer

        import asyncio
        from concurrent.futures import ThreadPoolExecutor

        # A single session and one worker, even with multiple Wyoming clients.
        enhancers = {}
        def convert(pcm, rate):
            if rate not in enhancers:
                enhancers[rate] = Enhancer(threads, source_rate=rate)
            return enhancers[rate].convert(pcm)
        worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="FlashSR")
        print(f"FlashSR · потоков {threads} · блок 300 мс")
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
                fmt.rate = 48000
                event = fmt.event()
        elif convert and AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            if chunk.rate != getattr(self, "_pulsar_source_rate", chunk.rate) or (chunk.width, chunk.channels) != (2, 1):
                raise ValueError("Inconsistent TTS audio format")
            blocks = convert(chunk.audio, chunk.rate)
            if mode == HYBRID:
                loop = asyncio.get_running_loop()
                while (data := await loop.run_in_executor(worker, next, blocks, None)) is not None:
                    for offset in range(0, len(data), PACKET_BYTES):
                        await emit(data[offset : offset + PACKET_BYTES])
            else:
                for data in blocks:
                    await emit(data)
            return
        await send(self, event)

    AsyncEventHandler.write_event = write_event
    print(f"Активный режим звука [{mode}]")
