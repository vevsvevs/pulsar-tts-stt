"""Real GigaEdge handler with an in-memory stand-in for the private PCM pipe."""
import asyncio
import unittest
from unittest.mock import AsyncMock

import gigaedge_tts as tts
from wyoming.tts import SynthesizeStart, SynthesizeChunk, Synthesize, SynthesizeStop

SECRET = "секретнаяфраза"


class SpeechTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = tts.Engine("unused", 2, "GigaEdge · женский", prepared=True)
        b = self.engine.bridge
        b.open, b.close, b.send = AsyncMock(), AsyncMock(), AsyncMock()
        b.read_u32, b.read_exact = AsyncMock(), AsyncMock(return_value=bytes(2400))
        self.bridge = b
        self.handler = tts.handler_factory(self.engine)(None, None)
        self.handler.write_event = AsyncMock()

    async def test_native_failure_is_not_replayed_or_forwarded(self):
        for status, code in tts.NATIVE_ERRORS.items():
            with self.subTest(code=code):
                self.bridge.send.reset_mock()
                self.handler.write_event.reset_mock()
                self.bridge.read_u32.side_effect = [2400, status]
                with self.assertLogs(tts.LOG, "ERROR") as log:
                    ok = await self.handler.handle_event(Synthesize(text=SECRET).event())
                self.assertFalse(ok)
                self.assertEqual(self.bridge.send.await_count, 1)
                self.assertEqual(len(log.output), 1)
                self.assertIn("код=" + code, log.output[0])
                self.assertIn("выдано=50 мс", log.output[0])
                self.assertNotIn(SECRET, log.output[0])
                events = [c.args[0] for c in self.handler.write_event.await_args_list]
                self.assertEqual([e.type for e in events], ["audio-start", "audio-chunk", "error"])
                self.assertEqual(events[-1].data, {"code": "tts_failed", "text": "tts_failed"})

    async def test_separate_failure_classes(self):
        for value, code in (([0], "NO_AUDIO"), ([3], "INVALID_SIZE"), ([480002], "INVALID_SIZE"),
                            ([TimeoutError(SECRET)], "TIMEOUT"), ([RuntimeError(SECRET)], "FAILED"),
                            ([asyncio.IncompleteReadError(SECRET.encode(), 60)], "TRUNCATED")):
            with self.subTest(code=code):
                self.bridge.read_u32.side_effect = value
                with self.assertLogs(tts.LOG, "ERROR") as log, self.assertRaises(tts.SynthesisFailure):
                    await self.engine.pcm(SECRET.encode(), AsyncMock())
                self.assertIn("код=" + code, log.output[0])
                self.assertNotIn(SECRET, log.output[0])
        self.assertEqual(tts.classify(tts.SynthesisFailure(SECRET)), "FAILED")
        self.bridge.read_u32.side_effect = [0xffff0003]
        with self.assertRaises(tts.SynthesisFailure) as cm:
            await self.bridge.handshake()
        self.assertEqual(tts.classify(cm.exception), "MODEL")

    async def test_punctuation_and_complete_fallback_do_not_repeat_audio(self):
        self.bridge.read_u32.side_effect = [2400, 0, 2400, 0]
        chunks = ("… ", "Готово.", " ! ", "Проверка.")
        events = [SynthesizeStart(), *(SynthesizeChunk(text=x) for x in chunks),
                  Synthesize(text=''.join(chunks)), SynthesizeStop()]
        with self.assertNoLogs(tts.LOG, "ERROR"):
            for e in events:
                self.assertTrue(await self.handler.handle_event(e.event()))
        self.assertEqual(self.bridge.send.await_count, 2)
        self.assertEqual([c.args[0].type for c in self.handler.write_event.await_args_list],
                         ["audio-start", "audio-chunk", "audio-chunk", "audio-stop", "synthesize-stopped"])

    async def test_output_reset_does_not_send_an_error_or_retry(self):
        self.bridge.read_u32.side_effect = [2400, 0]
        self.handler.write_event.side_effect = [None, ConnectionResetError(SECRET)]
        with self.assertNoLogs(tts.LOG, "ERROR"):
            self.assertFalse(await self.handler.handle_event(Synthesize(text=SECRET).event()))
        self.assertEqual(self.handler.write_event.await_count, 2)
        self.bridge.close.assert_awaited_once()

    async def test_failure_after_audio_then_fresh_request(self):
        self.bridge.read_u32.side_effect = [2400, 2400, 2400, 0]
        self.bridge.read_exact.side_effect = [bytes(2400), asyncio.IncompleteReadError(b"", 2400), bytes(2400)]
        with self.assertLogs(tts.LOG, "ERROR") as log:
            self.assertFalse(await self.handler.handle_event(Synthesize(text=SECRET).event()))
        self.assertIn("этап=payload", log.output[0])
        self.bridge.close.assert_awaited_once()
        self.assertTrue(await self.handler.handle_event(Synthesize(text="Второй").event()))
        self.assertEqual(self.bridge.open.await_count, 2)


if __name__ == "__main__":
    unittest.main()
