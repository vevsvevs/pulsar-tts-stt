"""One private SDK instance, with independent text and acoustic lifetimes."""

import asyncio
import contextlib
import logging
import signal
import struct
import time

from wyoming.server import AsyncServer

from experiment_frontend import piper_spelling, sdk_spelling
from frontend_pipeline import ATTACH, DETACH, LIMIT, serve as serve_text
from gigaedge_models import prepare
from gigaedge_tts import Engine, SpeechBridge, check_status, classify, handler_factory
from graph_cache import NATIVE, edge_view

LOG = logging.getLogger('pulsar.shared_speech')


class SharedSDK:
    def __init__(self, cfg):
        self.cfg = cfg
        self.source = prepare('tts') / 'model'
        self.engine = Engine(self.source, cfg['threads'], 'GigaEdge · женский', segmented=True)
        args = ('--shared', self.source, cfg['threads'], cfg['frontend_threads'])
        self.bridge = self.engine.bridge = SpeechBridge(NATIVE, args, 24000)
        self.view = contextlib.ExitStack()
        self.attached = False
        self.audio_ready = False
        self.watch = None

    async def open(self):
        await self.bridge.open()
        self.main = asyncio.current_task()
        self._watch()

    def _watch(self):
        proc = self.bridge.process

        async def watch():
            code = await proc.wait()
            # A dead native process also invalidates the logical voice PID.
            # Do not silently open a text-only replacement for a PCM request.
            # A failed cached graph terminates the child. Let the attach
            # handler complete its one safe stock fallback under this lock.
            async with self.bridge.lock:
                if self.bridge.process in (None, proc):
                    LOG.error('GigaEdge SDK · процесс завершился · exit=%s', code)
                    self.main.cancel()
        self.watch = asyncio.create_task(watch())

    async def _exchange(self, op, data=b''):
        await self.bridge.send(struct.pack('<II', len(data), op) + data)
        value = await self.bridge.read_u32(180)
        check_status(value)
        if value > 4 * LIMIT or (op and value):
            raise RuntimeError('Invalid SDK frame')
        return (await self.bridge.read_exact(value)).decode('utf-8') if value else ''

    async def prepare_async(self, raw, timings):
        async with self.bridge.lock:
            started = time.monotonic()
            data = sdk_spelling(raw.replace('\0', '')).encode('utf-8')
            try:
                result = await self._exchange(0, data)
            except BaseException:
                await self.bridge.close()
                raise
            timings[0] = time.monotonic() - started
            return piper_spelling(result)

    async def control(self, op):
        async with self.bridge.lock:
            if (op == ATTACH) == self.attached:
                return
            try:
                if op == DETACH:
                    await self._exchange(4)
                    self.view.close()
                    self.attached = False
                    return
                if not self.audio_ready:
                    import output_mode
                    output_mode.activate(self.cfg['mode'], self.cfg['threads'], private=True)
                    self.audio_ready = True
                path = self.view.enter_context(edge_view(self.source, self.cfg['threads']))
                try:
                    await self._exchange(3, str(path).encode() if path != self.source else b'')
                except Exception as exc:
                    if path == self.source:
                        raise
                    # A rejected optimized graph is safe to retry before synthesis.
                    LOG.warning('GigaEdge · ошибка кэша (%s), использую штатные графы', classify(exc))
                    self.view.close()
                    self.watch.cancel()
                    await asyncio.gather(self.watch, return_exceptions=True)
                    await self.bridge.close()
                    try:
                        await self.bridge.open()
                    except BaseException:
                        self.main.cancel()
                        raise
                    self._watch()
                    await self._exchange(3)
                self.attached = True
            except BaseException:
                await self.bridge.close()
                raise

    def close(self):
        self.view.close()


async def serve(socket, cfg):
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    sdk = SharedSDK(cfg)
    server = AsyncServer.from_uri('unix://' + socket + '.tts')
    try:
        await sdk.open()
        await server.start(handler_factory(sdk.engine))
        await serve_text(socket, sdk)
    finally:
        if sdk.watch:
            sdk.watch.cancel()
            await asyncio.gather(sdk.watch, return_exceptions=True)
        await server.stop()
        await sdk.bridge.close()
        sdk.close()
