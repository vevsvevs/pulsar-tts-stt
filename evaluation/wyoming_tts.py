#!/usr/bin/env python3
"""Клиент Wyoming TTS: список голосов и синтез в WAV."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import wave
from dataclasses import dataclass

from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncTcpClient
from wyoming.error import Error
from wyoming.info import Describe, Info
from wyoming.tts import Synthesize, SynthesizeVoice


@dataclass
class SynthResult:
    audio: bytes
    rate: int
    width: int
    channels: int
    elapsed: float  # От запроса до AudioStop, в секундах.
    ttfa: float  # От запроса до первого AudioChunk.

    @property
    def duration(self) -> float:
        return len(self.audio) / (self.rate * self.width * self.channels)

    @property
    def rtf(self) -> float:
        return self.elapsed / self.duration if self.duration else float("inf")

    def write_wav(self, path: str) -> None:
        with wave.open(path, "wb") as f:
            f.setnchannels(self.channels)
            f.setsampwidth(self.width)
            f.setframerate(self.rate)
            f.writeframes(self.audio)


async def describe(host: str, port: int, timeout: float = 15) -> Info:
    async with AsyncTcpClient(host, port) as client:
        await client.write_event(Describe().event())
        while True:
            event = await asyncio.wait_for(client.read_event(), timeout)
            if event is None:
                raise ConnectionError("server closed connection")
            if Info.is_type(event.type):
                return Info.from_event(event)


async def synthesize(
    host: str, port: int, text: str, voice: str | None = None, timeout: float = 60
) -> SynthResult:
    chunks: list[bytes] = []
    rate = width = channels = 0
    ttfa = None
    async with AsyncTcpClient(host, port) as client:
        start = time.perf_counter()
        await client.write_event(
            Synthesize(text=text, voice=SynthesizeVoice(name=voice) if voice else None).event()
        )
        while True:
            event = await asyncio.wait_for(client.read_event(), timeout)
            if event is None:
                raise ConnectionError("server closed connection before AudioStop")
            if Error.is_type(event.type):
                raise RuntimeError(Error.from_event(event).text)
            if AudioStart.is_type(event.type):
                s = AudioStart.from_event(event)
                rate, width, channels = s.rate, s.width, s.channels
            elif AudioChunk.is_type(event.type):
                c = AudioChunk.from_event(event)
                rate, width, channels = c.rate, c.width, c.channels
                if ttfa is None:
                    ttfa = time.perf_counter() - start
                chunks.append(c.audio)
            elif AudioStop.is_type(event.type):
                elapsed = time.perf_counter() - start
                break
    if not rate or ttfa is None:
        raise RuntimeError("no audio received")
    return SynthResult(b"".join(chunks), rate, width, channels, elapsed, ttfa)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=10200)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("describe")
    s = sub.add_parser("synth")
    s.add_argument("--voice")
    s.add_argument("--text", required=True)
    s.add_argument("--out", required=True)
    args = ap.parse_args()

    if args.cmd == "describe":
        info = asyncio.run(describe(args.host, args.port))
        voices = [
            {"program": p.name, "version": p.version, "voice": v.name, "languages": v.languages}
            for p in info.tts
            for v in p.voices
        ]
        print(json.dumps(voices, ensure_ascii=False, indent=1))
        return 0

    r = asyncio.run(synthesize(args.host, args.port, args.text, args.voice))
    r.write_wav(args.out)
    print(
        f"{args.out}: {r.duration:.2f}s audio, first audio {r.ttfa:.3f}s, total {r.elapsed:.3f}s, "
        f"RTF {r.rtf:.3f}, {r.rate} Hz"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
