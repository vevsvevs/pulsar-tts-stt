"""Stable Wyoming endpoint even when model workers are stopped."""

import asyncio
import contextlib
import logging
import os
import signal
import tempfile

from wyoming.error import Error
from wyoming.event import Event
from wyoming.event import async_read_event, async_write_event
from wyoming.info import Attribution, Info, TtsProgram, TtsVoice

from worker import Worker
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
    def __init__(self, directory, idle, default='Alisa', worker_factory=Worker, prepared=False):
        self.directory, self.idle, self.default = directory, idle, default
        self.factory = worker_factory
        self.prepared = prepared
        self.lock = asyncio.Lock()
        self.label = default
        self.family = self._family(default)
        self.workers = {family: self._worker(family) for family in ('Alisa', 'GigaEdge')}
        self.labels = {'Alisa': 'Alisa', 'GigaEdge': 'GigaEdge'}
        self.labels[self.family] = default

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
            yield self.workers[family]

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


async def proxy(worker, first, client_reader, client_writer, frontend=None):
    """One request lease, not one socket lease: idle sockets must not pin models."""
    streaming = first.type in ('synthesize-start', 'transcribe')
    input_stop = 'synthesize-stop' if first.type == 'synthesize-start' else 'audio-stop'
    output_stop = {'synthesize-start': 'synthesize-stopped', 'synthesize': 'audio-stop',
                   'transcribe': 'transcript', 'transcript': 'handled'}[first.type]
    if frontend is not None:
        from frontend_pipeline import prepare, SentenceBuffer
        if first.type == 'synthesize':
            first.data = dict(first.data, text=await prepare(frontend, first.data.get('text', '')))
    async with worker.connection() as (reader, writer):
        await async_write_event(first, writer)

        async def forward_in():
            if not streaming:
                return
            buffer = SentenceBuffer() if frontend is not None else None
            used_chunks = False
            async def chunk(text, separator=''):
                if text.strip():
                    normalized = await prepare(frontend, text)
                    await async_write_event(Event(type='synthesize-chunk', data={'text': normalized + separator}), writer)
            while True:
                event = await async_read_event(client_reader)
                if event is None:
                    raise EOFError('client disconnected')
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
                await async_write_event(event, writer)
                if event.type == input_stop:
                    return

        async def forward_out():
            while True:
                event = await async_read_event(reader)
                if event is None:
                    raise ConnectionError('model worker disconnected')
                await async_write_event(event, client_writer)
                if event.type == 'error':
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

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            authorized = True
            if self.conversation_peer is not None:
                from ha_assist import peer_allowed
                authorized = peer_allowed(writer.get_extra_info("peername"), self.conversation_peer)
            while (event := await async_read_event(reader)) is not None:
                if event.type == 'describe':
                    if not authorized:
                        info = Info.from_event(self.info)
                        info.handle = []
                        await async_write_event(info.event(), writer)
                    else:
                        await async_write_event(self.info, writer)
                    continue
                if event.type in ('synthesize', 'synthesize-start'):
                    name = 'tts'
                elif event.type == 'transcribe':
                    name = 'stt'
                elif event.type == 'transcript':
                    name = 'conversation'
                else:
                    await async_write_event(error('unsupported_event'), writer)
                    return
                if name == "conversation" and not authorized:
                    await async_write_event(error("conversation_forbidden"), writer)
                    continue
                worker = self.workers.get(name)
                if worker is None:
                    await async_write_event(error(name + '_disabled'), writer)
                    continue
                try:
                    if isinstance(worker, VoiceRouter):
                        try:
                            label = worker.select(event)
                        except ValueError:
                            await async_write_event(error('voice_not_found'), writer)
                            if event.type == 'synthesize-start':
                                return
                            continue
                        # Make the default explicit as the shared VITS worker
                        # cannot infer which of its two speakers was selected.
                        event.data = dict(event.data)
                        event.data['voice'] = dict(event.data.get('voice') or {}, name=VOICES[label][0])
                        async with worker.route(label) as selected:
                            await proxy(selected, event, reader, writer, self.workers.get('frontend'))
                    else:
                        await proxy(worker, event, reader, writer)
                except EOFError:
                    return
                except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                    LOG.error('%s worker: %s', name, type(exc).__name__)
                    await async_write_event(error(name + '_failed'), writer)
                    return
        except (ConnectionError, asyncio.IncompleteReadError, ValueError):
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


async def serve(tts, tts_idle, stt, supervised=False, tts_model='Alisa', conversation=None, supervisor_token=None, ha_env=None, conversation_peer=None, control=None, restart=None):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    with tempfile.TemporaryDirectory(prefix='pulsar-') as directory:
        workers = {}
        if tts:
            shared = 'PULSAR_EXPERIMENT_FRONTEND' not in os.environ
            workers['tts'] = VoiceRouter(directory, tts_idle * 60, tts_model, prepared=shared)
            if shared:
                workers['frontend'] = Worker('frontend', 'Общий текстовый конвейер', directory, 0,
                                             startup_timeout=600)
        if stt:
            workers['stt'] = Worker('stt', stt.label, directory, stt.idle,
                                    (stt.label, str(stt.folder), str(stt.threads)))
        handle = None
        if conversation is not None:
            if not supervised and not conversation_peer:
                raise ValueError("Standalone Conversation requires a trusted Wyoming peer")
            from conversation import program
            folder, threads, idle = conversation
            workers['conversation'] = Worker('conversation', 'GigaEdge LLM', directory, idle, (folder, str(threads)), supervisor_token=supervisor_token, ha_env=ha_env)
            handle = program(os.getenv('PULSAR_CHANNEL') == 'beta')
        gateway = Gateway(workers, information(tts, stt, handle), conversation_peer)
        server = await asyncio.start_server(gateway.handle, '0.0.0.0', 10200)
        dashboard = None
        discovery = None
        preload = None
        try:
            from monitor import serve as monitor_serve
            dashboard = await monitor_serve(workers, ingress_only=supervised, control=control)
            # One frontend starts with the service when TTS is enabled and
            # stays resident across all voice changes. The worker lock handles
            # any voice request arriving during warm-up.
            if 'frontend' in workers:
                async def warm_frontend():
                    async with workers['frontend'].connection():
                        print('SHARED_FRONTEND_READY',flush=True)
                preload=asyncio.create_task(warm_frontend())
                # The settings page remains accessible even if downloads fail.
                def observe(task):
                    if not task.cancelled() and task.exception() is not None:
                        print('Pulsar · общий конвейер не готов; повтор при обращении',flush=True)
                preload.add_done_callback(observe)
            print('Wyoming TCP 10200', flush=True)
            if supervised and supervisor_token:
                from ha_discovery import synchronize
                discovery = asyncio.create_task(synchronize(supervisor_token, gateway.info.data))
            if restart is None:
                await stop.wait()
            else:
                tasks = [asyncio.create_task(stop.wait()), asyncio.create_task(restart.wait())]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks: task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if preload is not None:
                preload.cancel()
                await asyncio.gather(preload,return_exceptions=True)
            if discovery is not None:
                discovery.cancel()
                await asyncio.gather(discovery, return_exceptions=True)
            server.close()
            await server.wait_closed()
            if dashboard:
                dashboard.close()
                await dashboard.wait_closed()
            await gateway.close()
