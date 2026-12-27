"""Reset a real TCP client just before delivering a GigaAM result, then reconnect.

Run in an isolated image with verified speech models. Use only synthetic audio,
keep it in memory and do not print the recognized text.
"""
import asyncio
import os
import socket
import struct
import tempfile
from unittest.mock import patch

import numpy as np
from wyoming.asr import Transcribe
from wyoming.audio import AudioStart, AudioChunk, AudioStop
from wyoming.event import async_read_event, async_write_event

import gateway
import gigaam
from gigaedge_models import BUNDLED
from gigaedge_tts import Engine
from worker import Worker


async def fixture():
    engine = Engine(BUNDLED / 'model', 1, 'GigaEdge · женский', prepared=True)
    data = bytearray()

    async def collect(event):
        data.extend(event.payload)

    try:
        await engine.pcm("Включи свет в комнате.".encode(), collect)
    finally:
        await engine.bridge.close()
    src = np.frombuffer(data, '<i2')
    assert len(src) > 8000
    return np.interp(np.arange(0, len(src), 1.5), np.arange(len(src)), src).astype('<i2').tobytes()


async def run(work):
    pcm = await fixture()
    label = os.environ.get('CHECK_MODEL', gigaam.ALIASES['v4_e2e_rnnt'])
    key = gigaam.MODELS[label]
    folder = gigaam.CACHE / key
    assert gigaam.valid(folder, key)
    worker = Worker('stt', label, work, 0, (label, str(folder), '2'))
    service = gateway.Gateway({'stt': worker}, gateway.information(False, None))
    ready, resume, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls, failed = [], []
    original = gateway.write_client

    async def observe(event, writer):
        calls.append(event.type)
        if len(calls) == 1:
            ready.set()
            await resume.wait()
        await original(event, writer)

    async def handle(reader, writer):
        try:
            await service.handle(reader, writer)
        except Exception as exc:
            failed.append(type(exc).__name__)
        finally:
            ended.set()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def send():
        r, w = await asyncio.open_connection("127.0.0.1", port)
        await async_write_event(Transcribe(language='ru').event(), w)
        await async_write_event(AudioStart(16000, 2, 1).event(), w)
        for i in range(0, len(pcm), 3200):
            await async_write_event(AudioChunk(16000, 2, 1, pcm[i:i+3200]).event(), w)
        await async_write_event(AudioStop().event(), w)
        return r, w

    try:
        with patch.object(gateway, 'write_client', observe):
            async with server:
                _, w = await send()
                await ready.wait()
                assert calls == ['transcript']
                pid = worker.pid
                w.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                                      struct.pack('ii', 1, 0))
                w.transport.abort()
                await asyncio.sleep(.05)
                resume.set()
                await ended.wait()
                assert calls == ['transcript'] and not failed
                ended.clear()
                r, w = await send()
                result = await async_read_event(r)
                assert result and result.type == 'transcript' and result.data.get('text')
                w.close()
                await w.wait_closed()
                await ended.wait()
                assert worker.pid == pid and pid and worker.active == worker.failures == 0
                assert calls == ['transcript', 'transcript'] and not failed
                print('REAL_STT_RESET_AND_RECOVERY_OK', key)
    finally:
        await service.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        asyncio.run(asyncio.wait_for(run(work), timeout=120))
