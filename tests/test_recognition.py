"""Concurrency, cancellation, and literal corrections without neural weights."""

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import gigaam
import recognition
import replacements
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop


class DockerOptions(unittest.TestCase):
    def test_modes(self):
        import output_mode as output

        for code, label in [
            ("native", output.ORIGINAL),
            ("resample48", output.RESAMPLE),
            ("flashsr48", output.RESAMPLE),
        ]:
            for value in (code, label):
                self.assertEqual(output.resolve_mode(value), label)

    def test_models(self):
        with patch.object(gigaam, "prepare") as prepare:
            engine = recognition.configure({"stt": True})
            self.assertEqual(engine.label, "GigaAM v4 RNN-T")
            prepare.assert_called_once_with("v4_rnnt", True, retain=True)
            for code, label in [
                ("ctc", "GigaAM v3 CTC"),
                ("e2e_ctc", "GigaAM v3 E2E CTC"),
                ("rnnt", "GigaAM v3 RNN-T"),
                ("e2e_rnnt", "GigaAM v3 E2E RNN-T"),
            ]:
                for value in (code, label):
                    engine = recognition.configure({"stt": True, "stt_model": value})
                    self.assertEqual(engine.label, label)
                    prepare.assert_called_with("v3_" + code, True, retain=True)
            for label, key in gigaam.MODELS.items():
                if not key.startswith("v3_"):
                    for value in (key, label):
                        engine = recognition.configure({"stt": True, "stt_model": value})
                        self.assertEqual(engine.label, label)
                        prepare.assert_called_with(key, True, retain=True)
            prepare.reset_mock()
            with self.assertRaises(ValueError):
                recognition.configure({"stt": True, "stt_model": "unknown"})
            prepare.assert_not_called()


class Corrections(unittest.TestCase):
    def test_dictionary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "user.json"
            path.write_text(
                json.dumps(
                    [
                        {"heard": "роба рок", "replace_with": "file"},
                        {"heard": "Пыль", "replace_with": "Dust"},
                    ]
                )
            )
            correct = replacements.build(
                [
                    {"heard": "роба", "replace_with": "short"},
                    {"heard": "роба рок", "replace_with": "Roborock"},
                    {"heard": "Roborock", "replace_with": "next"},
                    {"heard": "ёлка", "replace_with": "LED"},
                    {"heard": "x+1", "replace_with": r"\1"},
                    {"heard": "   ", "replace_with": "ignored"},
                ],
                path,
            )
            self.assertEqual(
                correct("РОБА  РОК, роба! проба ёлками ЕЛКА пыль x+1."),
                r"Roborock, short! проба ёлками LED Dust \1.",
            )
            path.write_text("{bad")
            self.assertEqual(replacements.build([], path)("Без правок"), "Без правок")


class Handler:
    async def write_event(self, event):
        self.reply = event


class ColdStart(unittest.IsolatedAsyncioTestCase):
    async def test_recognition_excludes_preload_retry_and_queue(self):
        engine = recognition.Engine(gigaam.DEFAULT, None, 2, 0)
        engine.private_stats = True
        client = recognition.with_stt(Handler, engine)()
        clock = self.enterContext(patch.object(recognition, "time")).monotonic
        clock.return_value = 10.

        async def unfinished_preload():
            # A failed speculative load is retried in the inference worker.
            clock.return_value += 5
            engine.loading = None

        async def worker(fn, *args):
            clock.return_value += 3
            result = fn(*args)
            clock.return_value += 2
            return result

        def load():
            clock.return_value += 4
            engine.model = object()

        def infer(pcm):
            clock.return_value += .25
            return "свет"

        engine.worker, engine.load, engine.infer = worker, load, infer
        engine.loading = asyncio.create_task(unfinished_preload())
        for expected_load in (9, 0):
            await client.handle_event(Transcribe(language="ru").event())
            await client.handle_event(AudioChunk(rate=16000, width=2, channels=1, audio=b"\1\0").event())
            self.assertTrue(await client.handle_event(AudioStop().event()))
            self.assertEqual(client.reply.data["_pulsar_stats"], dict(
                recognition=.25, longest=.25, parts=1, stt_queue=3, stt_load_wait=expected_load))

    async def test_long_stream(self):
        engine = recognition.Engine(
            gigaam.DEFAULT, None, 2, 0, [{"heard": "сяо ми", "replace_with": "Xiaomi"}]
        )
        seen = []
        words = iter(["сяо", "ми", "свет"])
        engine.private_stats = True
        clock = self.enterContext(patch.object(recognition, "time")).monotonic
        clock.return_value = 0.

        def infer(pcm):
            seen.append(bytes(pcm))
            clock.return_value += len(seen) / 8
            return next(words)

        engine.model = object()
        engine.infer = infer
        client = recognition.with_stt(Handler, engine)()
        await client.handle_event(Transcribe(language="ru", context={"id": 7}).event())
        sec = recognition.PCM_SECOND
        data = bytearray(b"\x01\x00" * (43 * 16000))
        data[16 * sec:17 * sec] = bytes(sec)
        for block in (data[:101], data[101:]):
            self.assertTrue(await client.handle_event(
                AudioChunk(rate=16000, width=2, channels=1, audio=bytes(block)).event()
            ))
            self.assertLess(len(client._stt_pcm), recognition.WINDOW)
        self.assertEqual(len(seen), 2)
        self.assertTrue(16 * sec < len(seen[0]) < 17 * sec)
        await client.handle_event(AudioStop().event())
        result = Transcript.from_event(client.reply)
        self.assertEqual(result.text, "Xiaomi свет")
        self.assertEqual(result.context, {"id": 7})
        self.assertEqual(b"".join(seen), data)
        stats = client.reply.data["_pulsar_stats"]
        self.assertEqual((stats["parts"], stats["recognition"], stats["longest"]), (3, .75, .375))

    async def test_preload(self):
        engine = recognition.Engine(
            gigaam.DEFAULT, None, 2, 60, [{"heard": "сяо ми", "replace_with": "Xiaomi"}]
        )
        cls = recognition.with_stt(Handler, engine)
        started = threading.Event()
        unblock = threading.Event()

        class Model:
            def recognize(self, audio, sample_rate):
                return "Сяо ми!"

        def load(*_):
            started.set()
            assert unblock.wait(5)
            return Model()

        async def open_stream(c, start=True):
            await c.handle_event(Transcribe(language="ru").event())
            if start:
                await c.handle_event(AudioStart(rate=16000, width=2, channels=1).event())

        async def chunk(c):
            await c.handle_event(
                AudioChunk(rate=16000, width=2, channels=1, audio=b"\x01\x00" * 1600).event()
            )

        async def stop(c):
            await c.handle_event(AudioStop().event())
            self.assertEqual(Transcript.from_event(c.reply).text, "Xiaomi!")

        with patch.object(gigaam, "load", side_effect=load) as loader:
            first, second = cls(), cls()
            await open_stream(first)
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            await open_stream(second)
            await asyncio.wait_for(asyncio.gather(chunk(first), chunk(second)), 1)
            unblock.set()
            await asyncio.gather(stop(first), stop(second))
            self.assertEqual(loader.call_count, 1)
            self.assertIsNotNone(engine.timer)
            engine.timer.cancel()
            engine.unload()
            # AudioStart is optional for clients that start directly with PCM.
            await open_stream(first, False)
            await chunk(first)
            await asyncio.wait_for(engine.loading, 2)
            self.assertEqual(loader.call_count, 2)
            self.assertIsNotNone(engine.timer)
            await stop(first)
            engine.timer.cancel()


if __name__ == "__main__":
    unittest.main()
