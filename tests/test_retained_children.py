"""Releasing weights in place must complete before readiness can be reused."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
import weakref

from wyoming.event import Event

import frontend_pipeline as frontend
import gigaam
from model_ready import ready_path
import recognition
import worker_memory


class PrivateConnection:
    def __init__(self, event):
        self.event = event
        self.reply = None

    async def run(self):
        await self.handle_event(self.event)

    async def handle_event(self, event):
        return True

    async def write_event(self, event):
        self.reply = event


class RetainedWorker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.socket = Path(directory) / 'worker.sock'
        self.marker = ready_path(self.socket)
        self.marker.touch()
        self.drop = Event(type='pulsar-unload')

    async def test_unload_drains_disconnected_handler_before_ack(self):
        entered, drained = asyncio.Event(), asyncio.Event()

        class Busy(PrivateConnection):
            async def handle_event(self, event):
                entered.set()
                await drained.wait()

        unload = AsyncMock()
        handler = worker_memory.with_unload(Busy, self.socket, unload)
        user = asyncio.create_task(handler(Event(type='synthesize')).run())
        await entered.wait()
        command = handler(self.drop)
        unload_task = asyncio.create_task(command.run())
        await asyncio.sleep(0)
        unload.assert_not_awaited()
        self.assertTrue(self.marker.exists())
        self.assertIsNone(command.reply)
        drained.set()
        await asyncio.wait_for(asyncio.gather(user, unload_task), 2)
        unload.assert_awaited_once()
        self.assertFalse(self.marker.exists())
        self.assertEqual(command.reply.type, 'pulsar-unloaded')

    async def test_no_control_in_an_active_stream_or_with_payload(self):
        unload = AsyncMock()
        handler = worker_memory.with_unload(PrivateConnection, self.socket, unload)
        stream = handler(None)
        self.assertTrue(await stream.handle_event(Event(type='transcribe')))
        self.assertFalse(await stream.handle_event(self.drop))
        await handler(Event(type='pulsar-unload', payload=b'bad')).run()
        await handler(Event(type='pulsar-unload', data={'bad': True})).run()
        unload.assert_not_awaited()
        self.assertTrue(self.marker.exists())

    async def test_failed_release_does_not_acknowledge(self):
        handler = worker_memory.with_unload(PrivateConnection, self.socket,
                                             AsyncMock(side_effect=RuntimeError()))
        command = handler(self.drop)
        with self.assertRaises(RuntimeError):
            await command.run()
        self.assertIsNone(command.reply)

    async def test_explicit_resume_only_for_eager_workers(self):
        unload, resume = AsyncMock(), AsyncMock()
        for eager in (False, True):
            handler = worker_memory.with_unload(PrivateConnection, self.socket, unload,
                                                 resume if eager else None)
            command = handler(Event(type='pulsar-resume'))
            await command.run()
            if eager:
                self.assertEqual(command.reply.type, 'pulsar-ready')
            else:
                self.assertIsNone(command.reply)
        resume.assert_awaited_once()
        unload.assert_not_awaited()

    async def test_private_stt_unload_waits_for_preload_and_reloads(self):
        engine = recognition.Engine(gigaam.DEFAULT, None, 2, 0)
        engine.private_stats = True
        handler = worker_memory.with_unload(
            recognition.with_stt(PrivateConnection, engine), self.socket, engine.suspend)
        started, finish = asyncio.Event(), asyncio.Event()
        loads = []

        async def load(fn):
            started.set()
            await finish.wait()
            engine.model = Mock()
            loads.append(weakref.ref(engine.model))

        engine.worker = load
        engine.start_recording()
        await started.wait()
        command = handler(self.drop)
        with patch.object(worker_memory, 'trim') as trim:
            pending = asyncio.create_task(command.run())
            await asyncio.sleep(0)
            self.assertFalse(pending.done())
            finish.set()
            await asyncio.wait_for(pending, 2)
            trim.assert_called_once()
        self.assertEqual(command.reply.type, 'pulsar-unloaded')
        self.assertIsNone(loads[0]())
        self.assertIsNone(engine.model)
        self.assertIsNone(engine.loading)
        preload = handler(Event(type='pulsar-preload'))
        await preload.run()
        self.assertEqual(preload.reply.type, 'pulsar-ready')
        self.assertEqual(len(loads), 2)
        self.assertIs(engine.model, loads[1]())

    async def test_profile_release_and_reopen(self):
        for profile in ('ruaccent', 'silero'):
            with self.subTest(profile=profile), \
                    patch('mitrokun_profiles.Mitrokun', side_effect=lambda *a: Mock()) as factory, \
                    patch.object(worker_memory, 'trim') as trim:
                pipe = frontend.Pipeline(dict(frontend_profile=profile, frontend_threads=2))
                initial = weakref.ref(pipe.external)
                await pipe.control(frontend.SUSPEND)
                self.assertIsNone(initial())
                self.assertIsNone(pipe.external)
                trim.assert_called_once()
                await pipe.control(frontend.RESUME)
                await pipe.control(frontend.RESUME)
                factory.assert_called_with(profile, 2)
                self.assertEqual(factory.call_count, 2)
                self.assertIsNotNone(pipe.external)
                pipe.close()


if __name__ == '__main__':
    unittest.main()
