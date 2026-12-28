"""Stable Wyoming endpoint even when model workers are stopped."""

import asyncio
import contextlib
import logging
import os
import time
import diagnostics

from wyoming.error import Error
from wyoming.event import Event
from wyoming.event import async_read_event, async_write_event
from wyoming.info import Attribution, Info, TtsProgram, TtsVoice

from worker import ClientDisconnected, StartupReported, Worker
from gigaedge_models import VOICES

LOG = logging.getLogger('pulsar.gateway')
VOICE = 'ru_RU-alisa-medium'
ATTR = Attribution(name='Pulsar TTS/STT', url='https://github.com/vevsvevs/pulsar-tts-stt')


def error(code, text=None):
    return Error(code=code, text=text or code).event()


def information(tts, stt, conversation=None):
    info = Info()
    if tts:
        name = 'Pulsar TTS' + (' Beta' if os.getenv('PULSAR_CHANNEL') == 'beta' else '')
        voices = [
            TtsVoice(name=voice_id, description=label, installed=True, version=None, languages=['ru'],
                     attribution=ATTR if speaker is None else Attribution(
                         name='GigaChat Team', url='https://huggingface.co/ai-sage/GigaEdge-Models'))
            for label, (voice_id, speaker) in VOICES.items()
        ]
        info.tts = [TtsProgram(name=name, description=name, attribution=ATTR, installed=True,
                               version=None, voices=voices, supports_synthesize_streaming=True)]
    if conversation is not None:
        info.handle = [conversation]
    return stt.describe(info.event()) if stt else info.event()


class VoiceRouter:
    """One independent cache per engine family; zero retains both once used.

    Global request lease still prevents interrupting a stream and respects
    the selected total TTS CPU thread budget. No model loads during discovery.
    """
    def __init__(self, directory, idle, default='Alisa', worker_factory=Worker, prepared=False, frontend=None):
        self.directory, self.idle, self.default = directory, idle, default
        self.factory = worker_factory
        self.prepared = prepared
        self.lock = asyncio.Lock()
        self.label = default
        self.family = self._family(default)
        self.workers = {family: self._worker(family) for family in ('Alisa', 'GigaEdge')}
        self.labels = {'Alisa': 'Alisa', 'GigaEdge': 'GigaEdge'}
        self.labels[self.family] = default
        self.frontend = frontend
        self.frontend_changed = asyncio.Event()
        if frontend is not None and frontend.unload_with_tts:
            for worker in self.workers.values():
                worker.on_stopped = self.frontend_changed.set

    async def reconcile_frontend(self):
        """Last-model exit wakes us; the periodic check also catches crashes.

        The route lock covers text preparation before acoustic startup and
        every streaming chunk. Never stop a frontend reserved by a TTS request.
        No other engine or discovery activity participates in this policy.
        """
        if self.frontend is None or not self.frontend.unload_with_tts:
            return
        while True:
            try:
                await asyncio.wait_for(self.frontend_changed.wait(), 1)
            except TimeoutError:
                pass
            self.frontend_changed.clear()
            async with self.lock:
                if (self.frontend.pid is not None and not self.frontend.active
                        and not any(w.pid is not None or w.active or w.stopping
                                    for w in self.workers.values())):
                    await self.frontend.unload()

    @staticmethod
    def _family(label):
        return 'Alisa' if VOICES[label][1] is None else 'GigaEdge'

    def _worker(self, family):
        return self.factory('tts', family, self.directory, self.idle, (family, '--prepared') if self.prepared else (family,),
                            startup_timeout=600, socket_id='tts-' + family.lower())

    def select(self, event):
        voice = event.data.get('voice') or {}
        if not isinstance(voice, dict):
            raise ValueError('Invalid voice')
        name = voice.get('name')
        if name in (None, ''):
            return self.default
        for label, (voice_id, _) in VOICES.items():
            if name == voice_id:
                return label
        raise ValueError('Unknown voice')

    @contextlib.asynccontextmanager
    async def route(self, label):
        async with self.lock:
            family = self._family(label)
            # Each worker owns its own idle timer, including no timeout.
            # A request to Alisa does not reset or end GigaEdge's lease.
            self.family = family
            self.label = self.labels[family] = label
            try:
                yield self.workers[family]
            finally:
                self.frontend_changed.set()

    def status(self):
        models = {
            family: dict(worker.status(), model_family=family, label=self.labels[family])
            for family, worker in self.workers.items()
        }
        row = dict(models[self.family])
        loaded = [m for m in models.values() if m['pid'] is not None]
        if len(loaded) > 1:
            row['label'] = 'Alisa + GigaEdge'
        row.update(models=list(models.values()),
                   active=sum(m['active'] for m in models.values()),
                   requests=sum(m['requests'] for m in models.values()),
                   failures=sum(m['failures'] for m in models.values()))
        # Another cached engine may still be resident while the latest is
        # unloaded (for example after an unsuccessful new load).
        states = {m['state'] for m in models.values()}
        for state in ('active', 'loading', 'unloading', 'idle', 'unloaded'):
            if state in states:
                row['state'] = state
                break
        return row

    async def close(self):
        async with self.lock:
            await asyncio.gather(*(worker.close() for worker in self.workers.values()))


class FrontendWorker(Worker):
    def __init__(self, directory, threads, unload_with_tts):
        super().__init__('frontend', 'Общий текстовый конвейер', directory, 0,
                         startup_timeout=600)
        self.threads = threads
        self.unload_with_tts = unload_with_tts

    def status(self):
        return dict(super().status(), threads=self.threads,
                    unload_with_tts=self.unload_with_tts)


@contextlib.asynccontextmanager
async def prepared_connection(worker, first, frontend):
    """Cold-start text and acoustic workers in parallel, under the route lease."""
    task = None
    text_request = frontend is not None and first.type == 'synthesize'
    if frontend is not None:
        from frontend_pipeline import prepare
        text = first.data.get('text', '') if text_request else ''
        if not isinstance(text, str):
            raise ValueError('Invalid synthesis text')
        task = asyncio.create_task(prepare(frontend, text) if text.strip() else frontend.warmup())
    try:
        async with worker.connection() as connection:
            if task is not None:
                result = await task
                if text_request and text.strip():
                    first.data = dict(first.data, text=result)
            yield connection
    finally:
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def write_client(event, writer):
    """A failed drain consumes this connection. Never send another error on it."""
    if writer.is_closing():
        raise ClientDisconnected()
    try:
        await async_write_event(event, writer)
    except OSError:
        raise ClientDisconnected() from None
    except (TypeError, RuntimeError):
        # asyncio can clear _write_ready during transport teardown. Keep
        # genuine serialization errors visible while the transport is open.
        if not writer.is_closing():
            raise
        raise ClientDisconnected() from None


async def proxy(worker, first, client_reader, client_writer, frontend=None):
    """One request lease, not one socket lease: idle sockets must not pin models."""
    streaming = first.type in ('synthesize-start', 'transcribe')
    input_stop = 'synthesize-stop' if first.type == 'synthesize-start' else 'audio-stop'
    output_stop = {'synthesize-start': 'synthesize-stopped', 'synthesize': 'audio-stop',
                   'transcribe': 'transcript', 'transcript': 'handled'}[first.type]
    if frontend is not None:
        from frontend_pipeline import prepare, SentenceBuffer
    trace = diagnostics.current()
    if trace:
        trace.stage = 'подготовка'
        trace.streaming = streaming
        if first.type == 'synthesize' and isinstance(first.data.get('text'), str):
            trace.chars = len(first.data['text'])
            trace.text_ready = time.monotonic()
            if frontend is None:
                trace.prepared(first.data['text'], '', first.data['text'])
        trace.fields['модель'] = 'в памяти' if getattr(worker, 'pid', None) else 'холодный запуск'
    async with prepared_connection(worker, first, frontend) as (reader, writer):
        if trace:
            trace.stage = 'обмен с моделью'
        if trace and first.type == 'synthesize':
            trace.dispatched = time.monotonic()
        await async_write_event(first, writer)

        async def forward_in():
            if not streaming:
                return
            buffer = SentenceBuffer() if frontend is not None else None
            used_chunks = False
            async def chunk(text, separator=''):
                if text.strip():
                    if trace:
                        trace.text_ready = trace.text_ready or time.monotonic()
                        trace.chars += len(text)
                    normalized = await prepare(frontend, text)
                    if trace:
                        trace.dispatched = trace.dispatched or time.monotonic()
                    await async_write_event(Event(type='synthesize-chunk', data={'text': normalized + separator}), writer)
            while True:
                try:
                    event = await async_read_event(client_reader)
                except (OSError, asyncio.IncompleteReadError):
                    raise ClientDisconnected() from None
                if event is None:
                    raise ClientDisconnected()
                if trace and trace.kind == 'tts' and event.type in ('synthesize', 'synthesize-chunk'):
                    raw = event.data.get('text', '')
                    if raw:
                        trace.input_at = trace.input_at or time.monotonic()
                        if buffer is None and (event.type == 'synthesize-chunk' or not trace.chars):
                            trace.chars += len(raw)
                            trace.text_ready = trace.text_ready or time.monotonic()
                            trace.prepared(raw, '', raw)
                            trace.dispatched = trace.dispatched or time.monotonic()
                if buffer is not None:
                    if event.type == 'synthesize-chunk':
                        text = event.data.get('text', '')
                        used_chunks = used_chunks or bool(text)
                        for part in buffer.feed(text):
                            await chunk(part, ' ')
                        continue
                    if event.type == 'synthesize':
                        # HA also sends the complete text for old implementations.
                        # Process it only if no real streaming chunks arrived.
                        if not used_chunks:
                            for part in buffer.feed(event.data.get('text', '')):
                                await chunk(part, ' ')
                        continue
                    if event.type == input_stop:
                        await chunk(buffer.finish())
                if trace and trace.kind == 'stt':
                    if event.type == 'audio-chunk':
                        trace.audio += len(event.payload or b'') / 32000
                    elif event.type == 'audio-stop':
                        trace.input_done = time.monotonic()
                        trace.fields['аудио'] = f'{trace.audio:.2f} с'
                await async_write_event(event, writer)
                if event.type == input_stop:
                    return

        async def forward_out():
            while True:
                event = await async_read_event(reader)
                if event is None:
                    raise ConnectionError('model worker disconnected')
                if event.data and '_pulsar_stats' in event.data:
                    stats = event.data.pop('_pulsar_stats')
                    if trace:
                        trace.worker_stats(stats)
                if trace and trace.kind == 'tts':
                    if event.type == 'audio-chunk' and event.payload:
                        rate = (event.data or {}).get('rate')
                        if rate in (22050, 24000, 48000):
                            trace.rate = rate
                        trace.audio_chunk(event.payload)
                sent = time.monotonic()
                await write_client(event, client_writer)
                if trace:
                    trace.write_wait += time.monotonic() - sent
                if event.type == 'error':
                    if trace:
                        trace.failure = 'WORKER_ERROR'
                        trace.fields['этап'] = trace.stage
                    worker.failures += 1
                if event.type in (output_stop, 'error') or (first.type == 'transcript' and event.type == 'not-handled'):
                    return

        send = asyncio.create_task(forward_in())
        receive = asyncio.create_task(forward_out())
        try:
            done, _ = await asyncio.wait((send, receive), return_when=asyncio.FIRST_COMPLETED)
            # After the final client input, keep the lease until inference/streaming finishes.
            if send in done:
                await send
            await receive
        finally:
            for task in (send, receive):
                if not task.done():
                    task.cancel()
            await asyncio.gather(send, receive, return_exceptions=True)


class Gateway:
    def __init__(self, workers, info, conversation_peer=None):
        self.workers = workers
        self.info = info
        self.conversation_peer = conversation_peer
        self.clients = set()
        self.paused = set()
        self.active = dict.fromkeys(('tts', 'stt', 'conversation'), 0)
        self.changed = asyncio.Condition()

    @contextlib.asynccontextmanager
    async def request(self, name):
        async with self.changed:
            await self.changed.wait_for(lambda: name not in self.paused)
            self.active[name] += 1
        try:
            with diagnostics.request(name):
                yield
        finally:
            async with self.changed:
                self.active[name] -= 1
                self.changed.notify_all()

    @contextlib.asynccontextmanager
    async def drain(self, names):
        # The settings controller serializes changes. Never wait for idle sockets.
        try:
            async with self.changed:
                self.paused.update(names)
                async with asyncio.timeout(120):
                    await self.changed.wait_for(lambda: not any(self.active[n] for n in names))
            yield
        finally:
            async with self.changed:
                self.paused.difference_update(names)
                self.changed.notify_all()

    def authorized(self, writer):
        from ha_assist import peer_allowed
        return peer_allowed(writer.get_extra_info("peername"), self.conversation_peer)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            while (event := await async_read_event(reader)) is not None:
                if event.type == 'describe':
                    if not self.authorized(writer):
                        info = Info.from_event(self.info)
                        info.handle = []
                        await write_client(info.event(), writer)
                    else:
                        await write_client(self.info, writer)
                    continue
                if event.type in ('synthesize', 'synthesize-start'):
                    name = 'tts'
                elif event.type == 'transcribe':
                    name = 'stt'
                elif event.type == 'transcript':
                    name = 'conversation'
                else:
                    await write_client(error('unsupported_event'), writer)
                    return
                async with self.request(name):
                    if name == "conversation" and not self.authorized(writer):
                        diagnostics.current().failure = 'CONVERSATION_FORBIDDEN'
                        await write_client(error("conversation_forbidden"), writer)
                        continue
                    worker = self.workers.get(name)
                    if worker is None:
                        diagnostics.current().failure = 'DISABLED'
                        await write_client(error(name + '_disabled'), writer)
                        continue
                    selected = worker
                    try:
                        if name == 'conversation' and hasattr(worker, 'ask'):
                            from conversation import respond
                            await write_client(await respond(worker, event), writer)
                        elif isinstance(worker, VoiceRouter):
                            try:
                                label = worker.select(event)
                            except ValueError:
                                diagnostics.current().failure = 'VOICE_NOT_FOUND'
                                await write_client(error('voice_not_found'), writer)
                                if event.type == 'synthesize-start':
                                    return
                                continue
                            # Make the default explicit as the shared VITS worker
                            # cannot infer which of its two speakers was selected.
                            event.data = dict(event.data)
                            event.data['voice'] = dict(event.data.get('voice') or {}, name=VOICES[label][0])
                            diagnostics.field('голос', label)
                            start = time.monotonic()
                            async with worker.route(label) as selected:
                                diagnostics.current().add('очередь', time.monotonic()-start)
                                await proxy(selected, event, reader, writer, self.workers.get('frontend'))
                        else:
                            await proxy(worker, event, reader, writer)
                    except ClientDisconnected:
                        diagnostics.current().failure = 'CLIENT_DISCONNECTED'
                        return
                    except (OSError, ValueError, RuntimeError, TimeoutError, asyncio.IncompleteReadError) as exc:
                        diagnostics.failure(exc)
                        process = getattr(selected, 'process', None)
                        diagnostics.process_exit(getattr(process, 'returncode', None))
                        if not isinstance(exc, StartupReported):
                            LOG.error('%s worker: %s', name, type(exc).__name__)
                        await write_client(error(name + '_failed'), writer)
                        return
        except (ClientDisconnected, ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            self.clients.discard(task)

    async def close(self):
        for task in self.clients.copy():
            task.cancel()
        await asyncio.gather(*self.clients, return_exceptions=True)
        await asyncio.gather(*(worker.close() for worker in self.workers.values()))
