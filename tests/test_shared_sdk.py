"""Deterministic tests of child/process ordering during a rejected graph load."""
import asyncio
from contextlib import nullcontext
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

import shared_speech as shared


class TestChildExit(unittest.IsolatedAsyncioTestCase):
    async def test_cached_model_exits_before_error_frame(self):
        with patch.object(shared, 'prepare', return_value=Path('/stock')):
            sdk = shared.SharedSDK(dict(threads=2, frontend_threads=1))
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
            sdk = shared.SharedSDK(dict(threads=2, frontend_threads=1))
        sdk.main = Mock()
        sdk.bridge.process = Mock(wait=AsyncMock(return_value=-9))
        sdk._watch()
        await sdk.watch
        sdk.main.cancel.assert_called_once()


if __name__ == '__main__':
    unittest.main()
