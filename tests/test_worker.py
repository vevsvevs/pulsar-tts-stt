"""Timer and state tests without depending on Unix sockets or neural weights."""

import asyncio
import tempfile
import signal
import unittest
from unittest.mock import AsyncMock, Mock, patch

from worker import Worker


class TimerTests(unittest.IsolatedAsyncioTestCase):
    async def test_initial_probe_keeps_only_untimed_recognizer(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        for name in ('stt', 'tts'):
            for idle, retain in ((0, False), (60, False), (60, True)):
                with self.subTest(name=name, idle=idle, retain=retain):
                    w = Worker(name, name, root, idle)
                    w.keep_process = retain
                    w.process = Mock(pid=42, returncode=None, wait=AsyncMock())
                    w.ready = w.model_measured = True
                    w.last_load = 1.25
                    w._model_command = AsyncMock()
                    w._schedule()
                    await w.finish_startup()
                    stays_loaded = name == 'stt' and not idle
                    self.assertEqual(w.resident, stays_loaded)
                    self.assertFalse(w.suspended)
                    self.assertEqual(w.pid, 42 if stays_loaded else None)
                    self.assertEqual(w.status()['startup_seconds'], 1.25)
                    self.assertIsNone(w.timer)
                    w._model_command.assert_not_awaited()
                    self.assertEqual(w.keep_process, retain)
                    w._cancel_timer()

    async def test_startup_does_not_evict_a_lease_request_or_hint(self):
        for flag in ('active', 'requests', 'prefetched'):
            w = Worker('tts', 'Alisa', '.', 60)
            w.process = Mock(pid=42, returncode=None)
            w._release_models = AsyncMock()
            setattr(w, flag, 1)
            await w.finish_startup()
            w._release_models.assert_not_awaited()

    async def test_unused_hint_releases_process_even_with_retention(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        w = Worker('tts', 'Alisa', root, 60)
        w.keep_process = w.prefetched = True
        proc = w.process = Mock(pid=42, returncode=None, wait=AsyncMock())
        w._model_command = AsyncMock()
        await w.finish_startup()
        self.assertIsNotNone(w.timer)
        w._cancel_timer()
        await w._unload_if_idle()
        proc.terminate.assert_called_once()
        w._model_command.assert_not_awaited()
        self.assertIsNone(w.pid)

    async def test_background_leases_protect_worker_but_do_not_count_as_requests(self):
        for name in ('tts', 'stt'):
            worker = Worker(name, name, '.', 60)
            worker.process = Mock(pid=42, returncode=None)
            worker.ready = True
            worker._connect = AsyncMock(return_value=(object(), Mock(wait_closed=AsyncMock())))
            async with worker.connection(count_request=False, prefetch=name == 'tts'):
                self.assertEqual(worker.status()['active'], 0)
                self.assertEqual(worker.status()['state'], 'loading')
                self.assertEqual(worker.requests, 0)
                with self.assertRaises(RuntimeError):
                    await worker.unload()
                async with worker.connection():
                    self.assertEqual(worker.status()['active'], 1)
                    self.assertEqual(worker.requests, 1)
                self.assertEqual(worker.status()['active'], 0)
                self.assertIsNone(worker.timer)
            self.assertIsNotNone(worker.timer)
            worker._cancel_timer()

    async def test_only_user_failures_increment_request_errors(self):
        for name in ('tts', 'stt'):
            for connect_error in (True, False):
                worker = Worker(name, name, '.', 0)
                worker._connect = AsyncMock(return_value=(object(), Mock(wait_closed=AsyncMock())))
                if connect_error:
                    worker._connect.side_effect = TimeoutError()
                for public in (False, True):
                    with self.assertRaises(TimeoutError):
                        async with worker.connection(count_request=public):
                            raise TimeoutError()
                    self.assertEqual((worker.active, worker.status()['active']), (0, 0))
                    self.assertEqual((worker.requests, worker.failures), (int(public), int(public)))

    async def test_idle_lease_and_cancel(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker('tts', 'Alisa', root, .03)
            writer = Mock()
            writer.wait_closed = AsyncMock()
            worker._connect = AsyncMock(return_value=(object(), writer))
            proc = Mock(pid=42, returncode=None)
            worker.process = proc
            worker.ready = True
            async def stop(reason):
                self.assertEqual(reason, 'простой')
                worker.process = None
                worker.ready = False
            worker._stop = AsyncMock(side_effect=stop)
            async with worker.connection():
                await asyncio.sleep(.06)
                self.assertEqual(worker.active, 1)
                worker._stop.assert_not_called()
            self.assertEqual(worker.active, 0)
            self.assertIsNotNone(worker.deadline)
            async with worker.connection():
                await asyncio.sleep(.06)
                worker._stop.assert_not_called()
            await asyncio.sleep(.08)
            worker._stop.assert_awaited_once()
            self.assertEqual(worker.status()['state'], 'unloaded')

    async def test_change_idle_keeps_real_last_request_time(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker('conversation', 'Agent', root, 0)
            worker.process = Mock(pid=42, returncode=None)
            worker._schedule()
            since = worker.idle_since
            await asyncio.sleep(.01)
            worker.set_idle(60)
            self.assertEqual(worker.deadline, since+60)
            worker.set_idle(120)
            self.assertEqual(worker.deadline, since+120)
            worker.set_idle(0)
            self.assertIsNone(worker.timer)

    async def test_memory_visible_until_process_terminates(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker('tts', 'Alisa', root, 1)
            ended = asyncio.Event()
            proc = Mock(pid=42, returncode=None)
            proc.wait = AsyncMock(side_effect=ended.wait)
            worker.process = proc
            worker.ready = True
            task = asyncio.create_task(worker._stop())
            await asyncio.sleep(0)
            self.assertEqual(worker.status()['state'], 'unloading')
            self.assertEqual(worker.pid, 42)
            ended.set()
            await task
            self.assertEqual(worker.status()['state'], 'unloaded')
            self.assertIsNone(worker.pid)

    async def test_zero_idle(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker('stt', 'GigaAM', root, 0)
            writer = Mock()
            writer.wait_closed = AsyncMock()
            worker._connect = AsyncMock(return_value=(object(), writer))
            worker.process = Mock(pid=42, returncode=None)
            worker.ready = True
            async with worker.connection():
                pass
            self.assertIsNone(worker.timer)
            self.assertEqual(worker.status()['state'], 'idle')
            worker._cancel_timer()

    async def test_trim_idle_only_without_unloading(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker('tts', 'Alisa', root, 0)
            worker.TRIM_DELAY = .02
            worker.TRIM_INTERVAL = .10
            writer = Mock()
            writer.wait_closed = AsyncMock()
            worker._connect = AsyncMock(return_value=(object(), writer))
            proc = Mock(pid=42, returncode=None)
            worker.process = proc
            worker.ready = True
            async with worker.connection():
                await asyncio.sleep(.04)
                proc.send_signal.assert_not_called()
            async with worker.connection():
                await asyncio.sleep(.04)
                proc.send_signal.assert_not_called()
            await asyncio.sleep(.06)
            proc.send_signal.assert_called_once_with(signal.SIGUSR1)
            self.assertEqual(worker.status()['state'], 'idle')
            async with worker.connection():
                pass
            await asyncio.sleep(.04)
            proc.send_signal.assert_called_once_with(signal.SIGUSR1)
            await asyncio.sleep(.08)
            self.assertEqual(proc.send_signal.call_count, 2)
            worker._cancel_timer()


    async def test_expiry_already_queued_does_not_override_zero_idle(self):
        for prefetched in (True, False):
            worker = Worker('tts', 'GigaEdge', '.', 0 if prefetched else 60, ('GigaEdge',))
            worker.process = Mock(pid=42, returncode=None)
            worker.ready = True
            worker.prefetched = prefetched
            worker._stop = AsyncMock()
            writer = Mock(wait_closed=AsyncMock())
            worker._connect = AsyncMock(return_value=(object(), writer))
            worker._expired()
            if prefetched:
                async with worker.connection():
                    pass
            else:
                worker.set_idle(0)
            await asyncio.sleep(.01)
            self.assertFalse(worker.prefetched)
            self.assertIsNone(worker.timer)
            worker._stop.assert_not_called()

    async def test_unconfirmed_prefetch_has_a_short_lease_even_at_zero(self):
        for confirmed in (False, True):
            worker = Worker('tts', 'GigaEdge', '.', 0, ('GigaEdge',))
            worker.PREFETCH_TTL = .025
            writer = Mock(wait_closed=AsyncMock())

            async def boot():
                worker.process = Mock(pid=42, returncode=None)
                worker.ready = True
                return object(), writer

            worker._connect = boot
            worker._stop = AsyncMock()
            async with worker.connection(count_request=False, prefetch=True):
                await asyncio.sleep(.04)
                worker._stop.assert_not_called()
            self.assertTrue(worker.prefetched)
            self.assertEqual(worker.requests, 0)
            self.assertIsNotNone(worker.timer)
            if confirmed:
                async with worker.connection():
                    self.assertFalse(worker.prefetched)
                    self.assertEqual(worker.requests, 1)
                self.assertIsNone(worker.timer)
            await asyncio.sleep(.05)
            self.assertEqual(worker._stop.await_count, int(not confirmed))

    async def test_unloaded_worker_reuses_pid_and_refreshes_model_timer(self):
        from model_ready import ready_path
        with tempfile.TemporaryDirectory() as root:
            w = Worker('stt', 'GigaAM', root, 60)
            w.process = Mock(pid=42, returncode=None, wait=AsyncMock())
            w.ready = w.model_measured = True
            w.requests = 1
            w.last_load = 12.5
            w._model_command = AsyncMock()
            await w.set_retention(True)
            marker = ready_path(w.socket)
            marker.touch()
            await w._unload_if_idle()
            w._model_command.assert_awaited_once_with(False)
            self.assertFalse(marker.exists())
            self.assertEqual((w.pid, w.status()['state'], w.status()['unload_in']), (42,'unloaded',None))
            self.assertFalse(w.resident or w.model_measured)
            w.set_idle(10)
            self.assertIsNone(w.timer)
            with patch('asyncio.open_unix_connection', return_value=(None,Mock(wait_closed=AsyncMock()))), \
                    patch('asyncio.create_subprocess_exec') as spawn:
                async with w.connection():
                    self.assertTrue(w.resident)
                    marker.write_text(f'42 {w.started} {w.started}')
                spawn.assert_not_called()
            self.assertTrue(w.model_measured)
            self.assertEqual(w.last_load, 0)
            self.assertIsNotNone(w.timer)
            w._cancel_timer()
            await w._unload_if_idle()
            await w.set_retention(False)
            self.assertIsNone(w.pid)

    async def test_release_serializes_with_next_request_and_rearms_prefetch(self):
        with tempfile.TemporaryDirectory() as root:
            w = Worker('tts', 'GigaEdge', root, 60, ('GigaEdge',))
            w.process = Mock(pid=44, returncode=None, wait=AsyncMock())
            w.ready = w.model_measured = True
            w.requests = 1
            await w.set_retention(True)
            entered, finish = asyncio.Event(), asyncio.Event()
            commands = []

            async def command(resume):
                commands.append(resume)
                entered.set()
                await finish.wait()

            async def prefetch():
                async with w.connection(count_request=False, prefetch=True):
                    self.assertTrue(w.ready and w.resident and w.model_measured)
                    self.assertEqual(commands, [False, True])

            w._model_command = command
            task = asyncio.create_task(w._unload_if_idle())
            await entered.wait()
            self.assertEqual(w.status()['state'], 'unloading')
            with patch('asyncio.open_unix_connection', return_value=(None,Mock(wait_closed=AsyncMock()))):
                waiting = asyncio.create_task(prefetch())
                await asyncio.sleep(.01)
                self.assertFalse(waiting.done())
                finish.set()
                await asyncio.gather(task,waiting)
            self.assertTrue(w.prefetched)
            self.assertEqual(w.status()['unload_in'], w.PREFETCH_TTL)
            self.assertEqual(w.requests,1)
            await w.close()
            self.assertIsNone(w.pid)

    async def test_missing_ack_falls_back_to_full_stop(self):
        with tempfile.TemporaryDirectory() as root:
            w = Worker('stt','GigaAM',root,60)
            process = w.process = Mock(pid=99,returncode=None,wait=AsyncMock())
            w.ready = True
            w.requests = 1
            await w.set_retention(True)
            w._model_command = AsyncMock(side_effect=EOFError())
            await w._unload_if_idle()
            w._model_command.assert_awaited_once_with(False)
            process.terminate.assert_called_once()
            self.assertFalse(w.suspended)
            self.assertIsNone(w.pid)

    async def test_native_workers_are_not_trimmed(self):
        with tempfile.TemporaryDirectory() as root:
            for name, args in [('conversation', ()), ('tts', ('GigaEdge',))]:
                worker = Worker(name, 'native', root, 0, args)
                worker.TRIM_DELAY = .01
                worker.ready = True
                proc = Mock(pid=42, returncode=None)
                worker.process = proc
                worker._schedule()
                await asyncio.sleep(.03)
                self.assertIsNone(worker.trim_timer)
                proc.send_signal.assert_not_called()


if __name__ == '__main__':
    unittest.main()
