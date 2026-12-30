"""One private SDK instance, with independent text and acoustic lifetimes."""

import asyncio
import contextlib
import logging
import os
import signal
import struct
import time
from concurrent.futures import ThreadPoolExecutor

import diagnostics
from experiment_frontend import piper_spelling, sdk_spelling
from frontend_pipeline import ATTACH, DETACH, LIMIT, RESUME, SUSPEND, serve as serve_text
from gigaedge_models import prepare
from gigaedge_tts import Engine, SpeechBridge, check_status, classify, handler_factory
from graph_cache import NATIVE, edge_view
from worker_memory import release, with_unload

LOG = logging.getLogger('pulsar.shared_speech')


class LoadTimes:
    """Measure wall time separately from the overlapping stages. No request data."""
    def __init__(self, *, cold=False):
        self.started = now = time.monotonic()
        self.stages = {}
        if cold:
            with contextlib.suppress(KeyError, ValueError):
                start = float(os.environ['PULSAR_SPEECH_STARTED'])
                if 0 < start <= now:
                    self.started = start
                    self.stages['Запуск Python и настройки'] = now - start

    @contextlib.contextmanager
    def measure(self, name):
        start = time.monotonic()
        try:
            yield
        finally:
            self.stages[name] = time.monotonic() - start

    def report(self, cfg, title):
        elapsed = time.monotonic() - self.started
        if cfg.get('diagnostics') or elapsed >= 2:
            lines = [title + '  ' + diagnostics.duration(elapsed)]
            if 'Импорт Wyoming' in self.stages or 'Аудиовыход' in self.stages:
                lines.append('Часть этапов шла параллельно')
            lines.extend(label + '  ' + diagnostics.duration(seconds)
                         for label, seconds in self.stages.items())
            diagnostics.block('GigaEdge', lines)


class SharedSDK:
    def __init__(self, cfg, *, standalone=False):
        self.cfg = cfg
        self.standalone = standalone
        self.suspended = False
        self.source = prepare('tts') / 'model'
        self.engine = Engine(self.source, cfg['threads'], 'GigaEdge · женский', segmented=True)
        # The existing bridge takes acoustic and text budgets separately.
        # Omitting the last argument would silently force text to one thread.
        args = ('--shared', self.source, cfg['threads'], cfg['threads'])
        self.bridge = self.engine.bridge = SpeechBridge(
            NATIVE, args, 24000, env=dict(os.environ, PULSAR_SDK_IDLE='1'))
        self.view = contextlib.ExitStack()
        self.attached = False
        self.audio_ready = False
        self.staged = None
        self.watch = None

    def _audio(self, times):
        with times.measure('Аудиовыход'):
            import output_mode
            output_mode.activate(self.cfg['mode'], self.cfg['threads'], private=True)
            self.audio_ready = True

    def _imports(self, times, voice):
        with times.measure('Импорт Wyoming'):
            self.handler = handler_factory(self.engine)
        if voice and not self.audio_ready:
            self._audio(times)

    def _graphs(self, times):
        with times.measure('Кэш графов ONNX'):
            return self.view.enter_context(edge_view(self.source, self.cfg['threads']))

    async def open(self, voice_first=False):
        times = LoadTimes(cold=True)
        # Only the synchronous setup runs on transient threads. Keep the
        # native pipes and the child watcher on this event loop. Join before
        # cleanup even on cancellation: the graph job owns a temporary view.
        with ThreadPoolExecutor(max_workers=2) as pool:
            imports = pool.submit(self._imports, times, voice_first)
            if voice_first:
                graphs = pool.submit(self._graphs, times)
            with times.measure('Запуск SDK и текстовая модель'):
                await self.bridge.open()
            await asyncio.wrap_future(imports)
            if voice_first:
                self.staged = (times, await asyncio.wrap_future(graphs))
            else:
                times.report(self.cfg, 'Холодный запуск текста')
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
            if self.suspended:
                raise RuntimeError('SDK text model is unloaded')
            started = time.monotonic()
            data = sdk_spelling(raw.replace('\0', '')).encode('utf-8')
            try:
                result = await self._exchange(0, data)
            except BaseException:
                await self.bridge.close()
                raise
            timings[0] = time.monotonic() - started
            return piper_spelling(result)

    async def _stop_native(self):
        self.watch.cancel()
        await asyncio.gather(self.watch, return_exceptions=True)
        self.watch = None
        await self.bridge.close()

    async def _suspend(self):
        if self.bridge.supports_suspend:
            await self._exchange(5)
        else:
            # A Dev overlay may temporarily run atop the previous binary.
            # Never keep its text weights resident after the last lease.
            await self._stop_native()
        self.attached = False
        self.suspended = True
        self.staged = None
        self.view.close()
        release()

    async def _resume(self):
        if self.bridge.supports_suspend:
            await self._exchange(6)
        else:
            await self.bridge.open()
            self._watch()
        self.suspended = False

    async def control(self, op):
        async with self.bridge.lock:
            if op == SUSPEND and self.attached and not self.standalone:
                raise RuntimeError('Shared SDK still has an acoustic lease')
            try:
                if op == SUSPEND:
                    if not self.suspended:
                        await self._suspend()
                    return
                if op == RESUME:
                    if self.suspended:
                        await self._resume()
                    if not self.standalone:
                        return
                    op = ATTACH
                if op not in (ATTACH, DETACH) or self.suspended:
                    raise RuntimeError('Unexpected SDK transition')
                if (op == ATTACH) == self.attached:
                    return
                if op == DETACH:
                    await self._exchange(4)
                    self.view.close()
                    self.attached = False
                    release()
                    return
                if self.staged:
                    times, path = self.staged
                    self.staged = None
                    title = 'Холодный запуск голоса'
                    await self._attach(path, times)
                else:
                    times = LoadTimes()
                    title = 'Голос при работающем SDK'
                    # The first client may have been Alisa. Do not initialize
                    # resampling or touch the graphs until Giga is requested.
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        audio = None if self.audio_ready else pool.submit(self._audio, times)
                        await self._attach(self._graphs(times), times)
                        if audio:
                            await asyncio.wrap_future(audio)
                self.attached = True
                times.report(self.cfg, title)
            except BaseException:
                await self.bridge.close()
                raise

    async def _attach(self, path, times):
        try:
            with times.measure('Акустическая модель'):
                await self._exchange(3, str(path).encode() if path != self.source else b'')
        except Exception as exc:
            if path == self.source:
                raise
            # A rejected optimized graph is safe to retry before synthesis.
            LOG.warning('GigaEdge · ошибка кэша (%s), использую штатные графы', classify(exc))
            self.view.close()
            await self._stop_native()
            with times.measure('Повторный запуск SDK'):
                try:
                    await self.bridge.open()
                except BaseException:
                    self.main.cancel()
                    raise
                self._watch()
            with times.measure('Акустика без кэша'):
                await self._exchange(3)

    def close(self):
        self.view.close()


async def serve(socket, cfg, *, standalone=False):
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    sdk = SharedSDK(cfg, standalone=standalone)
    server = None
    try:
        try:
            await sdk.open(voice_first=standalone or os.getenv('PULSAR_VOICE_FIRST') == '1')
            if standalone:
                await sdk.control(ATTACH)
        except Exception as exc:
            from worker import StartupReported
            LOG.error('GigaEdge TTS · этап=open · код=%s · потоков=%d', classify(exc), cfg['threads'])
            raise SystemExit(StartupReported.exit_code) from None
        from wyoming.server import AsyncServer
        if standalone:
            # With a separate Alisa normalizer, one private Wyoming socket
            # owns both text and acoustic sessions.
            handler = with_unload(sdk.handler, socket, lambda: sdk.control(SUSPEND),
                                  resume=lambda: sdk.control(RESUME))
            await AsyncServer.from_uri('unix://' + socket).run(handler)
        else:
            server = AsyncServer.from_uri('unix://' + socket + '.tts')
            await server.start(sdk.handler)
            await serve_text(socket, sdk)
    finally:
        if sdk.watch:
            sdk.watch.cancel()
            await asyncio.gather(sdk.watch, return_exceptions=True)
        if server:
            await server.stop()
        await sdk.bridge.close()
        sdk.close()
