"""Offline test only. Use a disposable container with an empty tmpfs at /data.

No waveform, client data or input utterances are logged or saved.
"""
import asyncio
import contextlib
import itertools
import json
import os
import tempfile
from pathlib import Path
from time import perf_counter as clock

import numpy as np
from gateway import FrontendWorker, Gateway, VoiceRouter, information
import settings
from wyoming.client import AsyncTcpClient
from wyoming.tts import Synthesize, SynthesizeVoice, SynthesizeStart, SynthesizeChunk, SynthesizeStop

PARTS = ("Готово.", " Сегодня на улице ", "двадцать три градуса. ",
         "Вечером ожидается небольшой дождь, ", "возьмите с собой зонт.")
PAIRS = ((1, 1), (2, 1), (4, 1), (1, 2), (1, 4), (4, 4))


async def feed(client, voice, stream):
    spec = SynthesizeVoice(name="ru_RU-alisa-medium" if voice == "alisa" else "ru_RU-gigaedge-" + voice)
    if stream:
        await client.write_event(SynthesizeStart(voice=spec).event())
        for part in PARTS:
            await client.write_event(SynthesizeChunk(text=part).event())
            await asyncio.sleep(.035)
    await client.write_event(Synthesize(text=''.join(PARTS), voice=spec).event())
    if stream:
        await client.write_event(SynthesizeStop().event())


def measure(start, chunks, hz):
    times, pcm = zip(*chunks)
    # Minimum head start required to play continuously, measured from first PCM.
    samples = np.array([len(p)//2 for p in pcm])
    deadlines = (samples.cumsum() - samples) / hz
    lag = np.array(times) - times[0] - deadlines
    signal = np.frombuffer(b''.join(pcm), '<i2')
    cuts = samples.cumsum()[:-1]
    jump = np.abs(signal[cuts].astype(int)-signal[cuts-1])
    # Detect exact non-silent repeats, including across event boundaries.
    span = hz // 10
    blocks = signal[:len(signal)//span*span].reshape(-1, span)
    voiced = [b.tobytes() for b in blocks if np.std(b) > 160]
    frames = [p for p in pcm if len(p) >= span and np.std(np.frombuffer(p, '<i2')) > 160]
    def ms(x):
        return round(float(x)*1000, 2)
    return dict(first=ms(times[0]-start), duration=ms(sum(samples)/hz), n=len(pcm),
                gap=ms(max(np.diff(times), default=0)), deficit=ms(max(lag)),
                edge=int(max(jump,default=0)), dup=len(voiced)-len(set(voiced)),
                dup_chunk=len(frames)-len(set(frames)), run=ms(times[-1]-start),
                first_chunk=ms(samples[0]/hz))


async def request(port, voice, stream, hz):
    async with AsyncTcpClient('127.0.0.1', port) as c:
        begin = clock()
        producer = asyncio.create_task(feed(c, voice, stream))
        chunks = []
        starts = 0
        try:
            while True:
                e = await c.read_event()
                now = clock()
                if not e or e.type == 'error':
                    raise RuntimeError("synthesis failed")
                if e.type == 'audio-start':
                    starts += 1
                elif e.type == 'audio-chunk':
                    assert e.data['rate'] == hz and e.payload
                    chunks.append((now, e.payload))
                elif e.type == 'audio-stop':
                    break
            if stream:
                assert (await c.read_event()).type == 'synthesize-stopped'
            assert chunks and starts == 1
        finally:
            await producer
    return measure(begin, chunks, hz)


def threads_of(pid):
    path = Path(f"/proc/{pid}/task/{pid}/children")
    ids = path.read_text().split() if path.exists() else []
    # The GigaEdge bridge runs in a child, Piper runs in the worker.
    return sum(len(list(Path(f"/proc/{p}/task").iterdir())) for p in (ids or [pid]))


async def case(t, f, hz, voice, stream):
    settings.save(dict(threads=t, frontend_threads=f, mode=settings.MODES[int(hz == 48000)]))
    with tempfile.TemporaryDirectory() as work:
        front = FrontendWorker(work, f, True)
        router = VoiceRouter(work, 0, prepared=True, frontend=front)
        gateway = Gateway({'tts': router, 'frontend': front}, information(True, None))
        worker = router.workers['Alisa' if voice == 'alisa' else 'GigaEdge']
        sync = asyncio.create_task(router.reconcile_frontend())
        server = await asyncio.start_server(gateway.handle, '127.0.0.1', 0)
        async with server:
            try:
                port = server.sockets[0].getsockname()[1]
                for i in range(3):
                    async with asyncio.timeout(90):
                        row = await request(port, voice, stream, hz)
                    assert worker.pid and front.pid
                    if i == 0:
                        pair = worker.pid, front.pid
                    assert pair == (worker.pid, front.pid)
                    print("PCM", json.dumps(dict(t=t,f=f,hz=hz,v=voice[0],s=int(stream),i=i,
                          nt=threads_of(worker.pid),nf=len(list(Path(f'/proc/{front.pid}/task').iterdir())),
                          **row), separators=(',',':')), flush=True)
                # Accelerate idle expiry only after all three complete responses.
                worker.set_idle(.03)
                async with asyncio.timeout(10):
                    while worker.pid or front.pid:
                        await asyncio.sleep(.05)
            finally:
                sync.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sync
                await gateway.close()


async def main():
    if os.getenv("PULSAR_EMPTY_TEST_DATA") != "1" or any(Path("/data").iterdir()):
        raise RuntimeError("Only run in a disposable container with empty /data")
    control = os.getenv('PULSAR_VOICE_CONTROL')
    if control:
        assert control in ('female', 'male', 'alisa')
        matrix = itertools.product(((1,1), (2,1), (4,1)), [48000], [control], [False, True])
    else:
        matrix = itertools.product(PAIRS, [48000, 24000], ['female','male'], [False, True])
    for (t,f), hz, v, s in matrix:
        await case(t, f, hz, v, s)
    print("MATRIX_OK")


if __name__ == '__main__':
    asyncio.run(main())
