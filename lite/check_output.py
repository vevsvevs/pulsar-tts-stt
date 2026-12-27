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

        # Wyoming boundaries are unrelated to the filter window. Even at
        # full scale (where peak limiting applies), packetization is inaudible.
        rng = np.random.default_rng(413)
        for amp in (6000, 32767):
            source = rng.integers(-amp, amp+1, 23719, dtype=np.int16).tobytes()
            expected = b"".join(convert(source, 24000))
            events.clear()
            await AsyncEventHandler.write_event(client, AudioStart(24000, 2, 1).event())
            i = 0
            for n in (1, 55, 56, 103, 1632, 2400, 2401, 4096, 7577, len(source)//2):
                block = source[i:i+2*n]
                await AsyncEventHandler.write_event(client, AudioChunk(24000, 2, 1, block).event())
                i += len(block)
                if i == len(source):
                    break
            assert len(events) > 1, 'No PCM before the end of the stream'
            await AsyncEventHandler.write_event(client, AudioStop().event())
            assert events[-1].type == 'audio-stop'
            assert b''.join(e.payload for e in events[1:-1]) == expected
        # A failed utterance must not leak its tail into the next request.
        from wyoming.error import Error
        events.clear()
        for msg in (AudioStart(24000, 2, 1), AudioChunk(24000, 2, 1, b'xx'*80),
                    Error(code='tts_failed', text='tts_failed'), AudioStart(24000, 2, 1),
                    AudioChunk(24000, 2, 1, bytes(300)), AudioStop()):
            await AsyncEventHandler.write_event(client, msg.event())
        assert [e.type for e in events] == ['audio-start','error','audio-start','audio-chunk','audio-stop']
        assert events[-2].payload == bytes(600)


asyncio.run(check())
