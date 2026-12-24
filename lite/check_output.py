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
    assert ("flashsr" in sys.modules) == (profile == output_mode.HYBRID)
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
    if profile == output_mode.RESAMPLE:
        assert y == base
    else:
        delta = np.frombuffer(y, "<i2").astype(float) - np.frombuffer(base, "<i2")
        spectrum = abs(np.fft.rfft(delta * np.hanning(len(delta))))
        freq = np.fft.rfftfreq(len(delta), 1 / 48000)
        assert np.linalg.norm(spectrum[freq > 11000]) > 10 * np.linalg.norm(spectrum[freq < 9500])
        await check_stream(client, events)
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


async def check_stream(client, events):
    import threading
    from types import SimpleNamespace
    from unittest.mock import patch

    import flashsr

    main_thread = threading.get_ident()
    calls = []
    real = flashsr.resample

    def track(*args):
        # Two resamplings per block. The third starts block two.
        if len(calls) == 2:
            assert [len(e.payload) for e in events] == [9600] * 3
        calls.append(threading.get_ident())
        return real(*args)

    async def send(c, msg):
        await AsyncEventHandler.write_event(c, msg.event())

    events.clear()
    other = SimpleNamespace()
    await send(client, AudioStart(22050, 2, 1))
    await send(other, AudioStart(22050, 2, 1))
    short = np.ones(441, dtype="<i2").tobytes()
    await send(other, AudioChunk(22050, 2, 1, short))
    # A short reply must reach the client before AudioStop.
    assert len(events) == 3 and len(events[-1].payload) == 1920
    events.clear()
    with patch.object(flashsr, "resample", track):
        source = np.random.default_rng(10).integers(-4000, 4000, 13231, dtype="<i2")
        await send(client, AudioChunk(22050, 2, 1, source.tobytes()))
    assert calls and main_thread not in calls and len(set(calls)) == 1
    assert all(0 < len(e.payload) <= output_mode.PACKET_BYTES for e in events)
    assert sum(len(e.payload) for e in events) == 2 * round(len(source) * 320 / 147)
    await send(client, AudioStop())
    await send(other, AudioStop())
    assert AudioStop.is_type(events[-2].type)
    assert AudioStop.is_type(events[-1].type)
    await send(client, AudioStart(22050, 2, 1))
    await send(client, AudioChunk(22050, 2, 1, bytes(2205 * 2)))
    assert events[-1].payload == bytes(9600)
    await send(client, AudioStop())
    assert AudioStop.is_type(events[-1].type)


asyncio.run(check())
