"""Model routing and streaming tests without inference weights or sockets."""

import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from gateway import VoiceRouter, information
from gigaedge_tts import handler_factory
from wyoming.event import Event
from wyoming.info import Info
from wyoming.tts import Synthesize, SynthesizeStart, SynthesizeVoice, SynthesizeChunk, SynthesizeStop


class FakeWorker:
    def __init__(self, name, label, directory, idle, args, startup_timeout, socket_id=None):
        self.label = label
        self.idle = idle
        self.pid = None
        self.unloads = 0
        self.closed = False
        self.requests = self.failures = 0
        self.active = 0
        self.stopping = False
        self.on_stopped = None

    @property
    def resident(self):
        return self.pid is not None

    async def release_unused(self):
        await self.unload()

    async def unload(self):
        self.unloads += 1
        self.pid = None
        if self.on_stopped is not None:
            self.on_stopped()

    async def close(self):
        self.closed = True
        await self.unload()

    def status(self):
        return dict(requests=self.requests, failures=self.failures, label=self.label, pid=self.pid,
                    active=0, state='idle' if self.pid else 'unloaded')


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_tries_default_first_and_continues_after_failure(self):
        frontend = Mock(shared=False, warmup=AsyncMock(), release_unused=AsyncMock())
        router = VoiceRouter('/tmp', 60, default='GigaEdge · мужской', frontend=frontend)
        order = []
        async def failed():
            order.append('GigaEdge')
            raise RuntimeError('private')
        router.workers['GigaEdge'].preload_model = failed
        frontend.warmup.side_effect = lambda: order.append('text')
        router.workers['Alisa'].preload_model = AsyncMock(side_effect=lambda: order.append('Alisa'))
        with patch('gateway.diagnostics.emit') as log:
            await router.prepare_voices()
        self.assertNotIn('private', str(log.call_args))
        self.assertEqual(order, ['GigaEdge', 'text', 'Alisa'])
        self.assertTrue(router.frontend_changed.is_set())
        self.assertFalse(router.preparing)
        self.assertEqual(router.status()['requests'], 0)
        self.assertEqual(router.label, 'GigaEdge · мужской')

    async def test_user_queued_during_startup_keeps_real_idle_interval(self):
        router = VoiceRouter('/tmp', 60)
        alisa = router.workers['Alisa']
        entered, release = asyncio.Event(), asyncio.Event()
        async def prepare():
            entered.set()
            await release.wait()
        alisa.preload_model = prepare
        alisa.process = Mock(pid=42, returncode=None)
        alisa._connect = AsyncMock(return_value=(None, Mock(wait_closed=AsyncMock())))
        alisa._release_models = AsyncMock()
        router.workers['GigaEdge'].preload_model = AsyncMock()
        async def request():
            async with router.route('Alisa') as worker:
                async with worker.connection():
                    pass
        task = asyncio.create_task(router.prepare_voices())
        await asyncio.wait_for(entered.wait(), 2)
        speech = asyncio.create_task(request())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(task, speech), 2)
        alisa._release_models.assert_not_awaited()
        self.assertEqual(alisa.requests, 1)
        self.assertIsNotNone(alisa.timer)
        alisa._cancel_timer()

    async def test_assist_hint_during_startup_keeps_its_voice(self):
        for idle in (0, 60):
            with self.subTest(idle=idle):
                router = VoiceRouter('/tmp', idle)
                alisa = router.workers['Alisa']
                async def prepare():
                    await router.prefetch('ru_RU-alisa-medium')
                    alisa.process = Mock(pid=42, returncode=None)
                alisa.preload_model = prepare
                alisa._release_models = AsyncMock()
                router.workers['GigaEdge'].preload_model = AsyncMock()
                await router.prepare_voices()
                alisa._release_models.assert_not_awaited()
                self.assertTrue(alisa.prefetched)
                self.assertEqual(alisa.status()['unload_in'], alisa.PREFETCH_TTL)
                alisa._connect = AsyncMock(return_value=(None, Mock(wait_closed=AsyncMock())))
                async with alisa.connection():
                    pass
                self.assertFalse(alisa.prefetched)
                self.assertEqual(alisa.status()['unload_in'], idle or None)
                alisa._cancel_timer()

    async def test_empty_stream_on_retained_alisa_does_not_skip_next_hint(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        router = VoiceRouter(root, 60)
        alisa = router.workers['Alisa']
        self.addAsyncCleanup(router.close)
        alisa.process = Mock(pid=42, returncode=None, wait=AsyncMock())
        alisa.suspended = alisa.keep_process = True
        with (patch('asyncio.open_unix_connection', return_value=(None,Mock(wait_closed=AsyncMock()))),
              patch('gateway.async_read_event', return_value=Event(type='pulsar-ready')),
              patch('gateway.async_write_event') as send):
            async with alisa.connection():
                pass  # The client disconnected before sending any text.
            self.assertTrue(alisa.resident)
            self.assertFalse(alisa.model_loaded)
            await router.prefetch('ru_RU-alisa-medium')
            self.assertEqual(send.await_args.args[0].type, 'pulsar-preload')
            self.assertTrue(alisa.prefetched)
            alisa.model_measured = True
            await router.prefetch('ru_RU-alisa-medium')
            send.assert_awaited_once()

    async def test_hint_never_starts_another_cold_voice_during_live_stream(self):
        router = VoiceRouter('/tmp', 0)
        async with router.route('Alisa'):
            other = router.workers['GigaEdge']
            other._connect = AsyncMock(side_effect=AssertionError('unexpected speculative attach'))
            await router.prefetch('ru_RU-gigaedge-male')
            other._connect.assert_not_called()
        self.assertIsNone(other.pid)

    async def test_mitrokun_kept_by_route_and_alisa_only(self):
        frontend = FakeWorker('frontend','text','/tmp',0,(),1)
        frontend.profile = 'ruaccent'
        frontend.shared = False
        router = VoiceRouter('/tmp',60,worker_factory=FakeWorker,frontend=frontend)
        lifecycle = asyncio.create_task(router.reconcile_frontend())
        try:
            async with router.route('Alisa') as alisa:
                # The frontend may finish preparation before the voice exists;
                # the route lease, not acoustic PID alone, prevents unloading.
                frontend.pid = 20
                router.frontend_changed.set()
                await asyncio.sleep(.02)
                self.assertEqual(frontend.pid,20)
                alisa.pid=21
            async with router.route('GigaEdge · женский') as giga:
                giga.pid=22
            # GigaEdge uses its own text service, so loading the voice cannot
            # keep Mitrokun alive after Alisa exits.
            await alisa.unload()
            for _ in range(10):
                if frontend.pid is None: break
                await asyncio.sleep(.01)
            self.assertIsNone(frontend.pid)
            self.assertEqual(frontend.unloads,1)
            self.assertEqual(giga.pid, 22)
        finally:
            lifecycle.cancel()
            await asyncio.gather(lifecycle,return_exceptions=True)
            await router.close()

    async def test_voice_discovery_does_not_load_text_models(self):
        frontend = FakeWorker('frontend', 'text', '/tmp', 0, (), 1)
        frontend.profile = 'ruaccent'
        frontend.shared = False
        router = VoiceRouter('/tmp', 60, worker_factory=FakeWorker, frontend=frontend)
        async with router.route('GigaEdge · мужской') as giga:
            giga.pid = 22
        self.assertIsNone(frontend.pid)
        self.assertIsNone(router.workers['Alisa'].pid)
        await router.close()

    async def test_switch_waits_and_reuses_vits(self):
        router = VoiceRouter('/tmp', 0, worker_factory=FakeWorker)
        a = router.workers['Alisa']
        a.requests, a.pid = 2, 1
        async def change():
            async with router.route('GigaEdge · женский') as g:
                self.assertEqual(a.pid, 1)
                g.pid = 2
                return g

        async with router.route('Alisa'):
            pending = asyncio.create_task(change())
            await asyncio.sleep(0)
            self.assertEqual(a.pid, 1)
            self.assertFalse(pending.done())
        g = await pending
        async with router.route('GigaEdge · мужской') as same:
            self.assertIs(g, same)
            self.assertEqual(g.pid, 2)
            self.assertEqual(router.status()['requests'], 2)
        async with router.route('Alisa') as new:
            self.assertEqual(g.pid, 2)
            self.assertIs(new, a)
            self.assertEqual(a.pid, 1)
            self.assertEqual(a.unloads + g.unloads, 0)
        await router.close()

    async def test_positive_timeout_keeps_independent_caches(self):
        router = VoiceRouter('/tmp', 60, worker_factory=FakeWorker)
        async with router.route('Alisa') as a:
            a.pid = 1
        async with router.route('GigaEdge · женский') as g:
            g.pid = 2
        async with router.route('GigaEdge · мужской') as same:
            self.assertIs(g, same)
        self.assertEqual(a.pid, 1)
        self.assertEqual(g.pid, 2)
        self.assertEqual(router.status()['label'], 'Alisa + GigaEdge')
        await a.unload()
        self.assertEqual(g.pid, 2)
        await router.close()

    async def test_catalogue_and_unknown(self):
        router = VoiceRouter('/tmp', 0, default='GigaEdge · мужской', worker_factory=FakeWorker)
        info = Info.from_event(information(True, None))
        self.assertTrue(info.tts[0].supports_synthesize_streaming)
        self.assertEqual({v.name for v in info.tts[0].voices},
                         {'ru_RU-alisa-medium','ru_RU-gigaedge-female','ru_RU-gigaedge-male'})
        self.assertEqual(router.select(Event(type='synthesize')), 'GigaEdge · мужской')
        self.assertEqual(router.select(Event(type='synthesize', data={'voice':{'name':'ru_RU-alisa-medium'}})), 'Alisa')
        with self.assertRaises(ValueError):
            router.select(Event(type='synthesize', data={'voice':{'name':'unknown'}}))

    async def test_stream_selects_speaker_and_emits_before_stop(self):
        class Engine:
            speaker = 1
            prepared = False
            pcm = AsyncMock()
            speak = AsyncMock()
        engine = Engine()
        handler = handler_factory(engine)(None, None)
        handler.write_event = AsyncMock()
        self.assertTrue(await handler.handle_event(SynthesizeStart(voice=SynthesizeVoice(name='ru_RU-gigaedge-male')).event()))
        self.assertTrue(await handler.handle_event(SynthesizeChunk(text='Первая фраза. Следующая').event()))
        self.assertEqual(engine.pcm.await_args.args[0], 'Первая фраза.'.encode())
        self.assertEqual(engine.pcm.await_args.args[2], 2)
        self.assertTrue(await handler.handle_event(Synthesize(text="Первая фраза. Следующая", voice=SynthesizeVoice(name="ru_RU-gigaedge-male")).event()))
        engine.speak.assert_not_awaited()
        self.assertTrue(await handler.handle_event(SynthesizeStop().event()))
        self.assertEqual(engine.pcm.await_count, 2)
        self.assertEqual(engine.pcm.await_args.args[0], 'Следующая'.encode())
        self.assertEqual([x.args[0].type for x in handler.write_event.await_args_list],
                         ['audio-start','audio-stop','synthesize-stopped'])

    async def test_prepared_segment_emits_without_punctuation_or_stop(self):
        class Engine:
            speaker = 1
            prepared = True
            pcm = AsyncMock()
            speak = AsyncMock()
        engine = Engine()
        handler = handler_factory(engine)(None, None)
        handler.write_event = AsyncMock()
        self.assertTrue(await handler.handle_event(SynthesizeStart().event()))
        text = 'Пе́рвая фра́за'
        self.assertTrue(await handler.handle_event(SynthesizeChunk(text=text).event()))
        engine.pcm.assert_awaited_once()
        self.assertEqual(engine.pcm.await_args.args[0], text.encode())
        self.assertTrue(await handler.handle_event(SynthesizeStop().event()))
        # An empty stop buffer emits no PCM in the real Engine. The already
        # synthesized sentence must not be sent a second time.
        self.assertEqual([call.args[0] for call in engine.pcm.await_args_list if call.args[0]], [text.encode()])
        self.assertEqual([call.args[0].type for call in handler.write_event.await_args_list],
                         ['audio-start', 'audio-stop', 'synthesize-stopped'])


if __name__ == '__main__':
    unittest.main()
