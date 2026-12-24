"""Model routing and streaming tests without inference weights or sockets."""

import asyncio
import unittest
from unittest.mock import AsyncMock

from gateway import VoiceRouter, information
from gigaedge_tts import handler_factory
from wyoming.event import Event
from wyoming.info import Info
from wyoming.tts import SynthesizeStart, SynthesizeVoice, SynthesizeChunk, SynthesizeStop


class FakeWorker:
    def __init__(self, name, label, directory, idle, args, startup_timeout):
        self.label = label
        self.closed = False
        self.requests = self.failures = 0

    async def close(self):
        self.closed = True

    def status(self):
        return dict(requests=self.requests, failures=self.failures, label=self.label)


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_switch_waits_and_reuses_vits(self):
        router = VoiceRouter('/tmp', 0, worker_factory=FakeWorker)
        a = router.worker
        a.requests = 2
        async def change():
            async with router.route('GigaEdge · женский') as g:
                self.assertTrue(a.closed)
                return g

        async with router.route('Alisa'):
            pending = asyncio.create_task(change())
            await asyncio.sleep(0)
            self.assertFalse(a.closed)
            self.assertFalse(pending.done())
        g = await pending
        async with router.route('GigaEdge · мужской') as same:
            self.assertIs(g, same)
            self.assertFalse(g.closed)
            self.assertEqual(router.status()['requests'], 2)
        async with router.route('Alisa') as new:
            self.assertTrue(g.closed)
            self.assertIsNot(new, a)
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
            pcm = AsyncMock()
        engine = Engine()
        handler = handler_factory(engine)(None, None)
        handler.write_event = AsyncMock()
        self.assertTrue(await handler.handle_event(SynthesizeStart(voice=SynthesizeVoice(name='ru_RU-gigaedge-male')).event()))
        self.assertTrue(await handler.handle_event(SynthesizeChunk(text='Первая фраза. Следующая').event()))
        self.assertEqual(engine.pcm.await_args.args[0], 'Первая фраза.'.encode())
        self.assertEqual(engine.pcm.await_args.args[2], 2)
        self.assertTrue(await handler.handle_event(SynthesizeStop().event()))
        self.assertEqual(engine.pcm.await_args.args[0], 'Следующая'.encode())
        self.assertEqual([x.args[0].type for x in handler.write_event.await_args_list],
                         ['audio-start','audio-stop','synthesize-stopped'])


if __name__ == '__main__':
    unittest.main()
