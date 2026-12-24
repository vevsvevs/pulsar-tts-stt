"""Timer and state tests without depending on Unix sockets or neural weights."""

import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from worker import Worker


class TimerTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_lease_and_cancel(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Worker('tts', 'Alisa', root, .03)
            writer = Mock()
            writer.wait_closed = AsyncMock()
            worker._connect = AsyncMock(return_value=(object(), writer))
            proc = Mock(pid=42, returncode=None)
            worker.process = proc
            worker.ready = True
            async def stop():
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


if __name__ == '__main__':
    unittest.main()
