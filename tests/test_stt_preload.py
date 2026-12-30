"""Prepare enabled speech services in the background without fake requests."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from wyoming.event import Event

import component_worker
import live
import recognition


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch('live.gigaam.CACHE', root))
        (root / live.gigaam.MODELS[live.settings.DEFAULTS['stt_model']]).mkdir()
        for name in ('live.model_store.cleanup', 'live.settings.save',
                     'live.diagnostics.block', 'live.diagnostics.configure'):
            self.enterContext(patch(name))
        self.emit = self.enterContext(patch('live.diagnostics.emit'))
        self.preload_stt = live.Worker.preload_stt
        self.prepare = self.enterContext(patch('live.Worker.preload_stt'))
        self.runtime = live.Runtime(root, None)

    async def asyncTearDown(self):
        await self.runtime.close()

    async def switch(self, *, startup=False, **changes):
        cfg = self.runtime.config | changes
        await self.runtime.switch(cfg, ({}, None), startup=startup)

    async def test_persistent_start_and_replacement(self):
        await self.switch(startup=True, stt=True, stt_idle=0)
        await self.runtime.stt_warmup
        self.prepare.assert_awaited_once()
        self.assertEqual(list(self.runtime.gateway.workers), ['stt'])
        worker = self.runtime.gateway.workers['stt']
        self.assertEqual(worker.requests, 0)
        await self.switch(log_dialogues=True)
        self.prepare.assert_awaited_once()
        await self.switch(stt_prepack=True)
        await self.runtime.stt_warmup
        self.assertEqual(self.prepare.await_count, 2)
        self.assertTrue(worker.closing)

    async def test_timed_startup_and_live_timer_change(self):
        await self.switch(startup=True, stt=True, stt_idle=3)
        self.assertIsNone(self.runtime.stt_warmup)
        self.prepare.assert_not_awaited()
        worker = self.runtime.gateway.workers['stt']
        self.assertFalse(worker.pid)
        await self.switch(stt_idle=0)
        await self.runtime.stt_warmup
        self.prepare.assert_awaited_once()
        self.assertIs(self.runtime.gateway.workers['stt'], worker)
        await self.switch(stt=False)
        self.assertIsNone(self.runtime.stt_warmup)
        await self.switch(stt=True)
        await self.runtime.stt_warmup
        self.assertEqual(self.prepare.await_count, 2)

    async def test_timed_prepacking_and_retention_wait_for_recording(self):
        await self.switch(startup=True, stt=True, stt_idle=1, stt_prepack=True, stt_keep_processes=True)
        self.assertIsNone(self.runtime.stt_warmup)
        worker = self.runtime.gateway.workers['stt']
        self.assertTrue(worker.keep_process)
        await self.switch(stt_prepack=False)
        self.assertIs(worker, self.runtime.gateway.workers['stt'])
        self.assertIsNone(self.runtime.stt_warmup)
        self.prepare.assert_not_awaited()

    async def test_timer_replaces_worker_when_active_packing_changes(self):
        with patch('live.diagnostics.block') as log:
            await self.switch(startup=True, stt=True, stt_idle=0, stt_prepack=True)
            await self.runtime.stt_warmup
            packed = self.runtime.gateway.workers['stt']
            self.assertIn('Упаковка весов  да', log.call_args.args[1])
            await self.switch(stt_idle=1)
            self.assertTrue(packed.closing)
            self.assertIsNone(self.runtime.stt_warmup)
            self.assertIn('Упаковка весов  нет', log.call_args.args[1])
            timed = self.runtime.gateway.workers['stt']
            await self.switch(stt_idle=1440)
            self.assertIs(timed, self.runtime.gateway.workers['stt'])
            self.assertTrue(self.runtime.config['stt_prepack'])
            await self.switch(stt_idle=0)
            await self.runtime.stt_warmup
            self.assertTrue(timed.closing)
            self.assertEqual(self.prepare.await_count, 2)
            self.assertIn('Упаковка весов  да', log.call_args.args[1])

    async def test_worker_and_startup_use_saved_timer_even_when_local_timer_is_zero(self):
        for idle, requested, enabled in ((0, True, True), (0, False, False), (1, True, False), (1440, True, False)):
            with self.subTest(idle=idle, requested=requested):
                cfg = live.settings.validate(dict(stt=True, stt_idle=idle, stt_prepack=requested,
                                                  stt_keep_processes=True), legacy=True)
                with patch('gigaam.prepare'):
                    self.assertIs(recognition.configure(cfg).prepack, enabled)
                with (patch('settings.load', return_value=cfg),
                      patch.object(recognition.Engine, '__init__', return_value=None) as init,
                      patch('wyoming.server.AsyncServer.from_uri', return_value=Mock(run=AsyncMock()))):
                    await component_worker.stt('probe.sock', (cfg['stt_model'], '.', '2'))
                self.assertIs(init.call_args.kwargs['prepack'], enabled)

    async def test_timer_enabled_while_waiting_for_other_models(self):
        async with self.runtime.startup_load:
            await self.switch(startup=True, stt=True, stt_idle=0)
            task = self.runtime.stt_warmup
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            await self.switch(stt_idle=1)
        await task
        self.prepare.assert_not_awaited()

    async def test_disabled_services_are_not_prepared(self):
        await self.switch(startup=True, stt=False, tts=False)
        self.assertIsNone(self.runtime.stt_warmup)
        self.assertIsNone(self.runtime.tts_warmup)
        self.prepare.assert_not_awaited()

    async def test_initial_loads_serialized_and_not_repeated_by_save(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def hold():
            entered.set()
            await release.wait()
        self.prepare.side_effect = hold
        with patch.object(live.VoiceRouter, 'prepare_voices') as voices:
            await self.switch(startup=True, stt=True, tts=True, stt_idle=0)
            await asyncio.wait_for(entered.wait(), 2)
            voices.assert_not_awaited()
            release.set()
            await asyncio.wait_for(self.runtime.tts_warmup, 2)
            await self.switch(log_dialogues=True)
            self.prepare.assert_awaited_once()
            voices.assert_awaited_once()
            self.assertEqual(self.runtime.gateway.workers['tts'].status()['requests'], 0)

    async def test_zero_timer_waits_for_in_progress_process_exit(self):
        await self.switch(stt=True, stt_idle=1)
        worker = self.runtime.gateway.workers['stt']
        stopping, exited = asyncio.Event(), asyncio.Event()

        async def wait():
            stopping.set()
            await exited.wait()

        worker.process = Mock(pid=42, returncode=None, wait=wait)
        worker.ready = worker.model_measured = True
        worker._connect = AsyncMock(return_value=(None, Mock(wait_closed=AsyncMock())))
        self.prepare.side_effect = self.preload_stt.__get__(worker)
        stop = asyncio.create_task(worker._unload_if_idle())
        await asyncio.wait_for(stopping.wait(), 2)
        with (patch('wyoming.event.async_read_event', return_value=Event(type='pulsar-ready')),
              patch('wyoming.event.async_write_event') as send):
            await self.switch(stt_idle=0)
            await asyncio.sleep(0)
            self.assertFalse(self.runtime.stt_warmup.done())
            exited.set()
            await asyncio.gather(stop, self.runtime.stt_warmup)
            self.assertEqual(send.await_args.args[0].type, 'pulsar-preload')
            self.assertEqual(worker.requests, 0)

    async def test_disable_while_loading(self):
        entered = asyncio.Event()
        async def hold():
            entered.set()
            await asyncio.Event().wait()
        self.prepare.side_effect = hold
        await self.switch(stt=True)
        task = self.runtime.stt_warmup
        await asyncio.wait_for(entered.wait(), 2)
        await self.switch(stt_idle=2)
        await self.switch(stt_idle=0)
        self.prepare.assert_awaited_once()
        await self.switch(stt=False)
        self.assertTrue(task.cancelled())
        self.assertNotIn('stt', self.runtime.gateway.workers)

    async def test_error_does_not_disable_service(self):
        self.prepare.side_effect = TimeoutError('secret')
        await self.switch(stt=True)
        await self.runtime.stt_warmup
        self.assertIn('stt', self.runtime.gateway.workers)
        self.assertNotIn('secret', str(self.emit.call_args))
        self.assertIn('повтор', str(self.emit.call_args))


class Base:
    async def handle_event(self, event):
        return False

    async def write_event(self, event):
        self.reply = event


class InternalProbe(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = recognition.Engine(live.gigaam.DEFAULT, None, 2, 0)
        self.handler = recognition.with_stt(Base, self.engine)()
        self.probe = Event(type='pulsar-preload')

    async def test_probe_restricted_to_private_worker(self):
        await self.handler.handle_event(self.probe)
        self.assertIsNone(self.engine.loading)
        self.assertFalse(hasattr(self.handler, 'reply'))

    async def test_concurrent_recording_reuses_load(self):
        self.engine.private_stats = True
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []
        async def load(fn):
            calls.append(fn)
            started.set()
            await release.wait()
            self.engine.model = object()
        self.engine.worker = load
        probe = asyncio.create_task(self.handler.handle_event(self.probe))
        await asyncio.wait_for(started.wait(), 2)
        self.engine.start_recording()
        self.assertFalse(probe.done())
        release.set()
        self.assertFalse(await probe)
        self.assertEqual(self.handler.reply.type, 'pulsar-ready')
        self.assertFalse(await self.handler.handle_event(self.probe))
        self.assertEqual(calls, [self.engine.load])
        self.assertIsNone(self.engine.loading)

    async def test_failed_load_can_retry(self):
        self.engine.private_stats = True
        with patch.object(self.engine, 'load', side_effect=ValueError()):
            with self.assertLogs(level='ERROR'):
                await self.handler.handle_event(self.probe)
            self.assertEqual(self.handler.reply.type, 'error')
            self.assertIsNone(self.engine.loading)
        self.engine.load = lambda: setattr(self.engine, 'model', object())
        await self.handler.handle_event(self.probe)
        self.assertEqual(self.handler.reply.type, 'pulsar-ready')


if __name__ == '__main__':
    unittest.main()
