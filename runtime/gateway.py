"""Stable Wyoming endpoint even when model workers are stopped."""

import asyncio
import contextlib
import logging
import os
import signal
import tempfile

from wyoming.error import Error
from wyoming.event import async_read_event, async_write_event
from wyoming.info import Attribution, Info, TtsProgram, TtsVoice

from worker import Worker

LOG = logging.getLogger('pulsar.gateway')
VOICE = 'ru_RU-alisa-medium'
ATTR = Attribution(name='Pulsar TTS/STT', url='https://github.com/vevsvevs/pulsar-tts-stt')


def error(code, text=None):
    return Error(code=code, text=text or code).event()


def information(tts, stt, conversation=None, tts_model='Alisa'):
    info = Info()
    if tts:
        name = 'Pulsar TTS' + (' Beta' if os.getenv('PULSAR_CHANNEL') == 'beta' else '')
        from gigaedge_models import VOICES
        voice_id, speaker = VOICES[tts_model]
        voice_attr = ATTR if speaker is None else Attribution(name='GigaChat Team', url='https://huggingface.co/ai-sage/GigaEdge-Models')
        voice = TtsVoice(name=voice_id, description=tts_model, attribution=voice_attr, installed=True,
                         version=None, languages=['ru'])
        info.tts = [TtsProgram(name=name, description=name, attribution=ATTR, installed=True,
                               version=None, voices=[voice], supports_synthesize_streaming=speaker is None)]
    if conversation is not None:
        info.handle = [conversation]
    return stt.describe(info.event()) if stt else info.event()


async def proxy(worker, first, client_reader, client_writer):
    """One request lease, not one socket lease: idle sockets must not pin models."""
    streaming = first.type in ('synthesize-start', 'transcribe')
    input_stop = 'synthesize-stop' if first.type == 'synthesize-start' else 'audio-stop'
    output_stop = {'synthesize-start': 'synthesize-stopped', 'synthesize': 'audio-stop',
                   'transcribe': 'transcript', 'transcript': 'handled'}[first.type]
    async with worker.connection() as (reader, writer):
        await async_write_event(first, writer)

        async def forward_in():
            if not streaming:
                return
            while True:
                event = await async_read_event(client_reader)
                if event is None:
                    raise EOFError('client disconnected')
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
    def __init__(self, workers, info):
        self.workers = workers
        self.info = info
        self.clients = set()
        self.preload_task = None

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            while (event := await async_read_event(reader)) is not None:
                if event.type == 'describe':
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
                worker = self.workers.get(name)
                if worker is None:
                    await async_write_event(error(name + '_disabled'), writer)
                    continue
                if name == 'stt' and 'conversation' in self.workers:
                    if self.preload_task is None or self.preload_task.done():
                        self.preload_task = asyncio.create_task(self.workers['conversation'].preload())
                try:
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
        if self.preload_task is not None:
            self.preload_task.cancel()
            await asyncio.gather(self.preload_task, return_exceptions=True)
        for task in self.clients.copy():
            task.cancel()
        await asyncio.gather(*self.clients, return_exceptions=True)
        await asyncio.gather(*(worker.close() for worker in self.workers.values()))


async def serve(tts, tts_idle, stt, webui, supervised=False, tts_model='Alisa', tts_folder=None, conversation=None):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    with tempfile.TemporaryDirectory(prefix='pulsar-') as directory:
        workers = {}
        if tts:
            args = (tts_model, str(tts_folder)) if tts_folder else ()
            workers['tts'] = Worker('tts', tts_model, directory, tts_idle * 60, args)
        if stt:
            workers['stt'] = Worker('stt', stt.label, directory, stt.idle,
                                    (stt.label, str(stt.folder), str(stt.threads)))
        handle = None
        if conversation is not None:
            from conversation import program
            folder, threads, idle = conversation
            workers['conversation'] = Worker('conversation', 'GigaEdge LLM', directory, idle, (folder, str(threads)))
            handle = program(os.getenv('PULSAR_CHANNEL') == 'beta')
        gateway = Gateway(workers, information(tts, stt, handle, tts_model))
        server = await asyncio.start_server(gateway.handle, '0.0.0.0', 10200)
        dashboard = None
        try:
            if webui:
                from monitor import serve as monitor_serve
                dashboard = await monitor_serve(workers, ingress_only=supervised)
            print('Wyoming TCP 10200', flush=True)
            await stop.wait()
        finally:
            server.close()
            await server.wait_closed()
            if dashboard:
                dashboard.close()
                await dashboard.wait_closed()
            await gateway.close()
