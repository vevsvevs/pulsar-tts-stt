"""Exercise process ownership, idle expiry, streaming and monitor without weights."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from wyoming.event import Event, async_read_event, async_write_event
from wyoming.info import Info

from gateway import Gateway, information
from conversation import program
from monitor import serve as monitor_serve
from worker import Worker

# An actual child process with the same private socket protocol. The real engines
# are exercised separately in the Docker smoke tests on both architectures.
FAKE = '''
import asyncio, sys
from wyoming.event import Event, async_read_event, async_write_event
async def handle(r, w):
    try:
        event = await async_read_event(r)
        if event is None: return
        if event.type == 'synthesize-start':
            await async_write_event(Event(type='audio-start'), w)
            while (e := await async_read_event(r)) is not None:
                if e.type == 'synthesize-stop': break
                await async_write_event(Event(type='audio-chunk', payload=b'xx'), w)
            await async_write_event(Event(type='audio-stop'), w)
            await async_write_event(Event(type='synthesize-stopped'), w)
        elif event.type == 'transcribe':
            while (e := await async_read_event(r)) is not None:
                if e.type == 'audio-stop': break
            await async_write_event(Event(type='transcript', data={'text':'test'}), w)
        else:
            await asyncio.sleep(.15)
            await async_write_event(Event(type='audio-stop'), w)
    finally:
        w.close()
async def main():
    async with await asyncio.start_unix_server(handle, sys.argv[2]) as server:
        await server.serve_forever()
asyncio.run(main())
'''


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        Path(self.tmp.name, 'component_worker.py').write_text(FAKE)
        # Absolute paths: the test runs from the source tree and in the image.
        paths = [str(Path(p).resolve()) for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p]
        # PYTHONPATH alone cannot shadow a module in the current directory; the
        # runtime tests run with CWD /app, so use a separate launch cwd.
        self.env = patch.dict(os.environ, {'PYTHONPATH': os.pathsep.join([self.tmp.name, *paths])})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.cwd)
        self.tts = Worker('tts', 'Test TTS', self.tmp.name, .08, startup_timeout=5)
        self.stt = Worker('stt', 'Test STT', self.tmp.name, 0, startup_timeout=5)
        self.gateway = Gateway({'tts': self.tts, 'stt': self.stt}, information(True, None))
        self.server = await asyncio.start_server(self.gateway.handle, '127.0.0.1', 0)
        self.addAsyncCleanup(self.gateway.close)
        self.addAsyncCleanup(self.close_server, self.server)
        self.reader, self.writer = await asyncio.open_connection('127.0.0.1', self.server.sockets[0].getsockname()[1])
        self.addAsyncCleanup(self.close_writer, self.writer)

    @staticmethod
    async def close_server(server):
        server.close()
        await server.wait_closed()

    @staticmethod
    async def close_writer(writer):
        writer.close()
        await writer.wait_closed()

    async def send(self, kind):
        await async_write_event(Event(type=kind), self.writer)

    async def receive(self):
        return await asyncio.wait_for(async_read_event(self.reader), 5)

    async def test_unload_preserves_connection_and_does_not_interrupt_stream(self):
        await self.send('describe')
        self.assertTrue(Info.from_event(await self.receive()).tts)
        self.assertIsNone(self.tts.pid)
        await self.send('synthesize-start')
        self.assertEqual((await self.receive()).type, 'audio-start')
        first = self.tts.pid
        self.assertIsNotNone(first)
        await asyncio.sleep(.2)  # idle time elapsed, but request still streaming
        self.assertEqual(self.tts.pid, first)
        await self.send('synthesize-chunk')
        self.assertEqual((await self.receive()).payload, b'xx')
        await self.send('synthesize-stop')
        self.assertEqual((await self.receive()).type, 'audio-stop')
        self.assertEqual((await self.receive()).type, 'synthesize-stopped')
        for _ in range(50):
            if self.tts.pid is None:
                break
            await asyncio.sleep(.02)
        self.assertIsNone(self.tts.pid)
        await self.send('describe')
        self.assertTrue(Info.from_event(await self.receive()).tts)
        await self.send('synthesize')
        self.assertEqual((await self.receive()).type, 'audio-stop')
        self.assertNotEqual(self.tts.pid, first)

    async def test_stt_kept_separate_and_zero_idle(self):
        await self.send('transcribe')
        await self.send('audio-start')
        await self.send('audio-stop')
        self.assertEqual((await self.receive()).data['text'], 'test')
        pid = self.stt.pid
        self.assertIsNotNone(pid)
        self.assertIsNone(self.tts.pid)
        await asyncio.sleep(.15)
        self.assertEqual(self.stt.pid, pid)
        await self.send('synthesize')
        self.assertEqual((await self.receive()).type, 'audio-stop')
        self.assertIsNotNone(self.tts.pid)
        self.assertNotEqual(self.tts.pid, pid)

    async def test_dashboard(self):
        server = await monitor_serve(self.gateway.workers, '127.0.0.1', 0)
        self.addAsyncCleanup(self.close_server, server)
        port = server.sockets[0].getsockname()[1]
        async def request(path, method='GET'):
            r, w = await asyncio.open_connection('127.0.0.1', port)
            w.write(f'{method} {path} HTTP/1.1\r\nHost: localhost\r\n\r\n'.encode())
            await w.drain()
            reply = await r.read()
            await self.close_writer(w)
            return reply.split(b'\r\n\r\n', 1)
        headers, page = await request('/')
        self.assertIn(b'200 OK', headers)
        self.assertIn(b'./api/status', page)
        _, payload = await request('/api/status')
        status = json.loads(payload)
        self.assertEqual([x['state'] for x in status['components']], ['unloaded', 'unloaded', 'disabled'])
        await self.send('transcribe')
        await self.send('audio-stop')
        self.assertEqual((await self.receive()).type, 'transcript')
        _, payload = await request('/api/status')
        status = json.loads(payload)
        self.assertGreater(status['components'][1]['rss_bytes'], 0)
        self.assertNotIn('token', payload.decode().lower())
        headers, _ = await request('/api/status', 'POST')
        self.assertIn(b'405', headers)


class StandaloneBoundary(unittest.IsolatedAsyncioTestCase):
    async def test_standalone_peer_boundary(self):
        # Actual TCP origins, independently of model/Unix-socket availability.
        workers = {key: Mock(name=key) for key in ('tts', 'stt')}
        for worker in workers.values():
            worker.close = AsyncMock()
        conversation = Worker('conversation', 'Test Conversation', '.', 10)
        conversation.close = AsyncMock()
        self.addCleanup(conversation._cancel_timer)
        workers['conversation'] = conversation
        # Real Worker request lease and timer; only inference transport is fake.
        writer = Mock()
        writer.wait_closed = AsyncMock()
        async def connect():
            conversation.process = Mock(pid=42, returncode=None)
            conversation.ready = True
            return object(), writer
        conversation._connect = AsyncMock(side_effect=connect)
        gateway = Gateway(workers, information(True, None, program()), '127.0.0.1')
        server = await asyncio.start_server(gateway.handle, '127.0.0.1', 0)
        self.addAsyncCleanup(gateway.close)
        self.addAsyncCleanup(GatewayTests.close_server, server)
        port = server.sockets[0].getsockname()[1]
        bad_r, bad_w = await asyncio.open_connection('127.0.0.1', port, local_addr=('127.0.0.2', 0))
        self.addAsyncCleanup(GatewayTests.close_writer, bad_w)
        good_r, good_w = await asyncio.open_connection('127.0.0.1', port)
        self.addAsyncCleanup(GatewayTests.close_writer, good_w)

        async def send(w, kind, data=None):
            await async_write_event(Event(type=kind, data=data or {}), w)
        async def receive(r):
            return await asyncio.wait_for(async_read_event(r), 5)
        async def simulate(worker, event, reader, writer):
            reply = {'transcribe':'transcript','synthesize':'audio-stop','transcript':'handled'}[event.type]
            if worker is conversation:
                async with worker.connection():
                    await async_write_event(Event(type=reply), writer)
            else:
                await async_write_event(Event(type=reply), writer)
        with patch('gateway.proxy', side_effect=simulate) as proxy:
            await send(bad_w, 'describe')
            info = Info.from_event(await receive(bad_r))
            self.assertTrue(info.tts)
            self.assertFalse(info.handle)
            await send(bad_w, 'transcript', {'text':'test', 'context': {'ip':'127.0.0.1'}})
            self.assertEqual((await receive(bad_r)).data['code'], 'conversation_forbidden')
            proxy.assert_not_called()
            await send(bad_w, 'transcribe')
            self.assertEqual((await receive(bad_r)).type, 'transcript')
            self.assertIsNone(conversation.pid)
            self.assertIsNone(conversation.deadline)
            conversation._connect.assert_not_called()
            await send(bad_w, 'synthesize')
            self.assertEqual((await receive(bad_r)).type, 'audio-stop')
            await send(good_w, 'describe')
            self.assertTrue(Info.from_event(await receive(good_r)).handle)
            await send(good_w, 'transcribe')
            self.assertEqual((await receive(good_r)).type, 'transcript')
            self.assertIsNone(conversation.pid)
            self.assertIsNone(conversation.deadline)
            conversation._connect.assert_not_called()
            await send(good_w, 'transcript', {'text':'test'})
            self.assertEqual((await receive(good_r)).type, 'handled')
            self.assertEqual(conversation.requests, 1)
            deadline = conversation.deadline
            self.assertIsNotNone(deadline)
            self.assertEqual(conversation.pid, 42)
            # Other Assist agents may use Pulsar STT/TTS; neither resets or
            # prolongs the actual idle deadline of our LLM.
            await send(good_w, 'transcribe')
            self.assertEqual((await receive(good_r)).type, 'transcript')
            await send(good_w, 'synthesize')
            self.assertEqual((await receive(good_r)).type, 'audio-stop')
            self.assertEqual(conversation.deadline, deadline)
            self.assertEqual(conversation.requests, 1)
            calls = proxy.call_count
            await send(bad_w, 'transcript', {'text':'test'})
            self.assertEqual((await receive(bad_r)).data['code'], 'conversation_forbidden')
            self.assertEqual(proxy.call_count, calls)
            self.assertEqual(conversation.deadline, deadline)
            await asyncio.sleep(.01)
            await send(good_w, 'transcript', {'text':'test again'})
            self.assertEqual((await receive(good_r)).type, 'handled')
            self.assertEqual(conversation.requests, 2)
            self.assertGreater(conversation.deadline, deadline)


if __name__ == '__main__':
    unittest.main()
