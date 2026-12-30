"""GigaEdge startup, independent text and voice leases and graph recovery."""
import asyncio
from contextlib import contextmanager, nullcontext
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

import shared_speech as shared


class TestVoiceStartup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = dict(threads=2, mode='resample48',
                        diagnostics=True, ha_token='PRIVATE-KEY')
        with patch.object(shared, 'prepare', return_value=Path('/stock')):
            self.sdk = shared.SharedSDK(self.cfg)
        self.assertEqual(self.sdk.bridge.args, ('--shared', '/stock/model', '2', '2'))
        self.addCleanup(self.sdk.close)
        self.sdk._watch = Mock()
        self.sdk._exchange = AsyncMock()
        self.sdk.bridge.open = AsyncMock()
        self.sdk.bridge.close = AsyncMock()
        self.audio = self.enterContext(patch('output_mode.activate'))
        self.logs = self.enterContext(patch.object(shared.diagnostics, 'block'))
        self.enterContext(patch.dict(shared.os.environ,
                                     PULSAR_SPEECH_STARTED=str(time.monotonic())))
        self.released = []

    @contextmanager
    def graphs(self, source, threads):
        self.assertEqual((source, threads), (Path('/stock/model'), 2))
        try:
            yield Path('/cache-PRIVATE-PATH')
        finally:
            self.released.append(True)

    async def test_gateway_only_requests_voice_setup_for_a_giga_lease(self):
        from gateway import FrontendWorker, SharedVoice
        for voice_requested in (False, True):
            with self.subTest(voice_requested=voice_requested), tempfile.TemporaryDirectory() as root:
                frontend = FrontendWorker(root, 1)
                voice = SharedVoice(frontend, root, 0)
                frontend.users['GigaEdge'] = voice
                requested = voice if voice_requested else frontend
                # Stop at exec. No actual model process or socket is required.
                with patch('asyncio.create_subprocess_exec', side_effect=OSError()) as spawn, \
                        self.assertRaises(OSError):
                    await requested.warmup()
                env = spawn.call_args.kwargs['env']
                self.assertEqual(env['PULSAR_VOICE_FIRST'], '1' if voice_requested else '0')
                self.assertGreater(float(env['PULSAR_SPEECH_STARTED']), 0)

    async def test_cold_voice_prepares_graphs_audio_and_text_together(self):
        # Fail deterministically if any of the three operations starts
        # waiting for either of the other two to finish before proceeding.
        started = threading.Barrier(3, timeout=5)

        def graphs(source, threads):
            started.wait()
            return self.graphs(source, threads)

        async def open_native():
            await asyncio.to_thread(started.wait)

        self.sdk.bridge.open.side_effect = open_native
        self.audio.side_effect = lambda *a, **k: started.wait()
        with patch.object(shared, 'edge_view', side_effect=graphs) as view:
            await self.sdk.open(voice_first=True)
            self.sdk._exchange.assert_not_awaited()
            self.assertFalse(self.sdk.attached)
            await self.sdk.control(shared.ATTACH)
            await self.sdk.control(shared.ATTACH)
            view.assert_called_once()
            self.audio.assert_called_once_with('resample48', 2, private=True)
            self.sdk._exchange.assert_awaited_once_with(3, b'/cache-PRIVATE-PATH')
            self.assertFalse(self.released)
            self.logs.assert_called_once()
            result = str(self.logs.call_args)
            self.assertNotIn('PRIVATE', result)
            for label in ('Холодный запуск голоса', 'Python', 'Wyoming', 'SDK',
                          'Аудиовыход', 'Акустическая модель', 'Кэш графов', 'параллельно'):
                self.assertIn(label, result)
            await self.sdk.control(shared.DETACH)
            self.assertEqual(self.released, [True])
            self.sdk.bridge.close.assert_not_awaited()

    async def test_alisa_first_then_repeated_voice_attachments(self):
        with patch.object(shared, 'edge_view', side_effect=self.graphs) as view:
            await self.sdk.open()
            view.assert_not_called()
            self.audio.assert_not_called()
            self.sdk._exchange.assert_not_awaited()
            self.assertIn('Холодный запуск текста', str(self.logs.call_args))
            for i in range(2):
                await self.sdk.control(shared.ATTACH)
                self.assertIn('при работающем SDK', str(self.logs.call_args))
                self.assertNotIn('Холодный запуск', str(self.logs.call_args))
                self.assertEqual(view.call_count, i+1)
                self.assertTrue(self.sdk.attached)
                await self.sdk.control(shared.DETACH)
            self.assertEqual(self.released, [True, True])
            self.audio.assert_called_once()
            self.sdk.bridge.open.assert_awaited_once()
            self.sdk._exchange.assert_has_awaits([call(3, b'/cache-PRIVATE-PATH'), call(4)] * 2)

    async def test_failed_native_start_releases_staged_graphs(self):
        self.sdk.bridge.open.side_effect = RuntimeError('PRIVATE')
        with patch.object(shared, 'edge_view', side_effect=self.graphs), \
                self.assertRaises(RuntimeError):
            await self.sdk.open(voice_first=True)
        self.sdk.close()
        self.assertEqual(self.released, [True])
        self.sdk._watch.assert_not_called()

    async def test_already_configured_output_is_not_wrapped_again(self):
        self.sdk.audio_ready = True
        with patch.object(shared, 'edge_view', side_effect=self.graphs):
            await self.sdk.open(voice_first=True)
            await self.sdk.control(shared.ATTACH)
        self.audio.assert_not_called()
        self.assertTrue(self.sdk.attached)

    async def test_suspend_releases_text_and_reloads_without_respawning(self):
        self.sdk.bridge.supports_suspend = True
        with patch.object(shared, 'edge_view', side_effect=self.graphs), \
                patch.object(shared, 'release') as trim:
            await self.sdk.open(voice_first=True)
            await self.sdk.control(shared.ATTACH)
            await self.sdk.control(shared.DETACH)
            await self.sdk.control(shared.SUSPEND)
            await self.sdk.control(shared.SUSPEND)
            self.assertTrue(self.sdk.suspended)
            self.assertEqual(self.released, [True])
            self.assertEqual(trim.call_count, 2)
            with self.assertRaises(RuntimeError):
                await self.sdk.prepare_async('test', [0., 0., 0.])
            await self.sdk.control(shared.RESUME)
            await self.sdk.control(shared.RESUME)
            self.assertFalse(self.sdk.suspended or self.sdk.attached)
            await self.sdk.control(shared.ATTACH)
            self.assertTrue(self.sdk.attached)
            attach = call(3, b'/cache-PRIVATE-PATH')
            self.assertEqual(self.sdk._exchange.await_args_list, [attach, call(4), call(5), call(6), attach])
            self.audio.assert_called_once()
            self.sdk.bridge.open.assert_awaited_once()
            self.sdk.bridge.close.assert_not_awaited()

    async def test_standalone_suspend_releases_both_then_reopens_before_ack(self):
        self.sdk.standalone = True
        self.sdk.bridge.supports_suspend = True
        with patch.object(shared, 'edge_view', side_effect=self.graphs):
            await self.sdk.open(voice_first=True)
            await self.sdk.control(shared.ATTACH)
            await self.sdk.control(shared.SUSPEND)
            self.assertFalse(self.sdk.attached)
            self.assertTrue(self.sdk.suspended)
            self.assertEqual(self.released, [True])
            await self.sdk.control(shared.RESUME)
            self.assertTrue(self.sdk.attached)
            self.assertFalse(self.sdk.suspended)
            attach = call(3, b'/cache-PRIVATE-PATH')
            self.assertEqual(self.sdk._exchange.await_args_list, [attach, call(5), call(6), attach])
            self.sdk.bridge.open.assert_awaited_once()
            self.sdk.bridge.close.assert_not_awaited()

    async def test_bridge_negotiates_retention_with_previous_dev_binary(self):
        self.sdk.bridge.read_u32 = AsyncMock(side_effect=[24000 | (1 << 30), 24000])
        await self.sdk.bridge.handshake()
        self.assertTrue(self.sdk.bridge.supports_suspend)
        await self.sdk.bridge.handshake()
        self.assertFalse(self.sdk.bridge.supports_suspend)
        self.sdk.watch = asyncio.create_task(asyncio.sleep(100))
        await self.sdk.control(shared.SUSPEND)
        self.assertIsNone(self.sdk.watch)
        self.sdk.bridge.close.assert_awaited_once()
        await self.sdk.control(shared.RESUME)
        self.sdk.bridge.open.assert_awaited_once()
        self.sdk._watch.assert_called_once()
        self.sdk._exchange.assert_not_awaited()

    async def test_initialization_failure_never_listens_or_logs_private_data(self):
        from worker import StartupReported
        self.sdk.bridge.open.side_effect = RuntimeError('PRIVATE')
        with patch.object(shared, 'SharedSDK', return_value=self.sdk), \
                patch.object(shared, 'edge_view', side_effect=self.graphs), \
                patch.object(asyncio.get_running_loop(), 'add_signal_handler'), \
                patch('wyoming.server.AsyncServer.from_uri') as create, \
                self.assertLogs(shared.LOG, 'ERROR') as log, \
                self.assertRaises(SystemExit) as failure:
            await shared.serve('/socket', self.cfg, standalone=True)
        self.assertEqual(failure.exception.code, StartupReported.exit_code)
        create.assert_not_called()
        self.sdk.bridge.close.assert_awaited_once()
        self.assertEqual(self.released, [True])
        self.assertNotIn('PRIVATE', str(log.output))

    async def test_standalone_has_no_text_endpoint_and_attaches_before_listen(self):
        import component_worker
        server = Mock()

        async def listen(handler):
            self.assertTrue(self.sdk.attached)
            self.assertTrue(issubclass(handler, self.sdk.handler))

        server.run = AsyncMock(side_effect=listen)
        with patch.object(shared, 'SharedSDK', return_value=self.sdk), \
                patch.object(shared, 'edge_view', side_effect=self.graphs), \
                patch.object(asyncio.get_running_loop(), 'add_signal_handler'), \
                patch.object(shared, 'serve_text') as text, \
                patch('wyoming.server.AsyncServer.from_uri', return_value=server) as create:
            await component_worker.gigaedge('/socket', self.cfg, False)
            text.assert_not_awaited()
            create.assert_called_once_with('unix:///socket')
            server.run.assert_awaited_once()
            self.sdk.bridge.close.assert_awaited_once()
            self.assertEqual(self.released, [True])


class TestChildExit(unittest.IsolatedAsyncioTestCase):
    async def test_cached_model_exits_before_error_frame(self):
        with patch.object(shared, 'prepare', return_value=Path('/stock')):
            sdk = shared.SharedSDK(dict(threads=2))
        sdk.audio_ready = True
        sdk.main = Mock()
        exited = asyncio.Event()
        child = Mock(wait=exited.wait)
        sdk.bridge.process = child
        sdk._watch()
        old = sdk.watch
        replacement = Mock(wait=asyncio.Event().wait)

        async def open_new():
            sdk.bridge.process = replacement

        calls = []

        async def exchange(op, data=b''):
            calls.append((op, data))
            if data:
                # Model rejected. wait() wins against the diagnostic read.
                exited.set()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                raise RuntimeError('bad graph')

        sdk._exchange = exchange
        sdk.bridge.open = open_new
        sdk.bridge.close = AsyncMock()
        try:
            with patch.object(shared, 'edge_view', return_value=nullcontext(Path('/cached'))):
                await sdk.control(shared.ATTACH)
                self.assertTrue(old.done())
                sdk.main.cancel.assert_not_called()
                self.assertIs(sdk.bridge.process, replacement)
                self.assertTrue(sdk.attached)
                await sdk.control(shared.ATTACH)
                await sdk.control(shared.DETACH)
                self.assertFalse(sdk.attached)
                self.assertEqual(calls, [(3,b'/cached'), (3,b''), (4,b'')])
                sdk.bridge.close.assert_awaited_once()
        finally:
            sdk.watch.cancel()
            await asyncio.gather(sdk.watch, return_exceptions=True)
            sdk.close()

    async def test_unexpected_exit_invalidates_both_leases(self):
        with patch.object(shared, 'prepare', return_value=Path('/stock')):
            sdk = shared.SharedSDK(dict(threads=2))
        sdk.main = Mock()
        sdk.bridge.process = Mock(wait=AsyncMock(return_value=-9))
        sdk._watch()
        await sdk.watch
        sdk.main.cancel.assert_called_once()


if __name__ == '__main__':
    unittest.main()
