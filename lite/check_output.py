"""Test the actual Wyoming writer in a fresh process for each selected profile."""

import asyncio
import sys

import numpy as np
import output_mode
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.server import AsyncEventHandler


async def check():
    from types import SimpleNamespace

    client = SimpleNamespace()
    events = []

    async def record(self, event):
        events.append(event)

    AsyncEventHandler.write_event = record
    profile = getattr(output_mode, sys.argv[1])
    output_mode.activate(profile, threads=2)
    x = np.random.default_rng(42).integers(-8000, 8001, 4410, dtype=np.int16).tobytes()
    for msg in (AudioStart(22050, 2, 1), AudioChunk(22050, 2, 1, x), AudioStop()):
        await AsyncEventHandler.write_event(client, msg.event())
    assert AudioStart.is_type(events[0].type) and AudioStop.is_type(events[-1].type)
    rate = 22050 if profile == output_mode.ORIGINAL else 48000
    assert all(e.data["rate"] == rate for e in events[:-1])
    y = b"".join(e.payload for e in events[1:-1])
    assert len(y) == rate * 2 // 5
    if profile == output_mode.ORIGINAL:
        assert y == x
        await check_24k(client, events, profile)
        return
    from resampler import convert

    base = b"".join(convert(x))
    assert y == base
    await check_24k(client, events, profile)
    print("Wyoming output verified", profile)


async def check_24k(client, events, profile):
    source = np.random.default_rng(42).integers(-8000, 8001, 4800, dtype=np.int16).tobytes()
    events.clear()
    for msg in (AudioStart(24000, 2, 1), AudioChunk(24000, 2, 1, source), AudioStop()):
        await AsyncEventHandler.write_event(client, msg.event())
    rate = 24000 if profile == output_mode.ORIGINAL else 48000
    assert all(e.data['rate'] == rate for e in events[:-1])
    y = b''.join(e.payload for e in events[1:-1])
    assert len(y) == rate * 2 // 5
    if profile == output_mode.ORIGINAL:
        assert y == source
    elif profile == output_mode.RESAMPLE:
        from resampler import convert
        assert y == b''.join(convert(source, 24000))


asyncio.run(check())
