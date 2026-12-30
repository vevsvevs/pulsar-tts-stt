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

from gateway import Gateway, VoiceRouter, FrontendWorker, information
from conversation import program
from monitor import serve as monitor_serve
from worker import StartupReported, Worker

# An actual child process with the same private socket protocol. The real engines
# are exercised separately in the Docker smoke tests on both architectures.
FAKE = '''
import asyncio, sys, struct
from wyoming.event import Event, async_read_event, async_write_event
attached = False
async def handle(r, w, text_api=False):
    global attached
    try:
        if text_api:
            try: n = struct.unpack('<I', await r.readexactly(4))[0]
            except asyncio.IncompleteReadError: return
            if n in (1 << 28, (1 << 28) + 1):
                attached = n == 1 << 28
                with open(sys.argv[2] + '.transitions', 'a') as log:
                    log.write('+' if attached else '-')
                w.write(struct.pack('<I', 0))
                await w.drain()
                return
            text = await r.readexactly(n & ((1 << 29) - 1))
            await asyncio.sleep(.03)
            w.write(struct.pack('<I', len(text)) + text)
            if n & (1 << 31):
                w.write(struct.pack('<3d', .03, 0., 0.))
            if n & (1 << 30):
                w.write(struct.pack('<I', 0))
            await w.drain()
            return
        if sys.argv[1] == 'frontend':
            assert attached, 'acoustic session must be attached first'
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
    if sys.argv[1] == 'frontend':
        async def text_api(r, w):
            await handle(r, w, text_api=True)
        async with await asyncio.start_unix_server(handle, sys.argv[2] + '.tts'):
            async with await asyncio.start_unix_server(text_api, sys.argv[2]) as server:
                await server.serve_forever()
    else:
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

    async def test_startup_error_is_private_and_not_logged_twice(self):
        agent = Worker('conversation', 'Agent', self.tmp.name, 0)
        agent._connect = AsyncMock(side_effect=StartupReported('private-test-marker'))
        self.gateway.workers['conversation'] = agent
        with self.assertNoLogs('pulsar.gateway', 'ERROR'):
            await self.send('transcript')
            response = await self.receive()
        self.assertEqual(response.type, 'error')
        self.assertEqual(response.data['code'], 'conversation_failed')
        self.assertNotIn('private-test-marker', str(response.data))
        self.assertEqual(agent.failures, 1)
        self.assertEqual(agent._connect.await_count, 1)

    async def test_live_swap_waits_for_stream_and_preserves_connection(self):
        await self.send('synthesize-start')
        self.assertEqual((await self.receive()).type, 'audio-start')
        async def disable():
            async with self.gateway.drain({'tts'}):
                self.gateway.info = information(False, None)
                await self.gateway.workers.pop('tts').close()
        task = asyncio.create_task(disable())
        await asyncio.sleep(.03)
        self.assertFalse(task.done())
        self.assertEqual(self.gateway.paused, {'tts'})
        await self.send('synthesize-chunk')
        self.assertEqual((await self.receive()).payload, b'xx')
        await self.send('synthesize-stop')
        self.assertEqual((await self.receive()).type, 'audio-stop')
        self.assertEqual((await self.receive()).type, 'synthesize-stopped')
        await asyncio.wait_for(task, 5)
        await self.send('describe')
        self.assertFalse(Info.from_event(await self.receive()).tts)
        self.assertFalse(self.gateway.paused)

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

    async def use_frontend(self, *, idle=.6, profile='ruaccent'):
        frontend = FrontendWorker(self.tmp.name, 2, profile=profile)
        frontend.startup_timeout = 5
        router = VoiceRouter(self.tmp.name, idle, prepared=True, frontend=frontend)
        for w in router.workers.values():
            w.startup_timeout = 5
        self.gateway.workers.update(tts=router, frontend=frontend)
        task = asyncio.create_task(router.reconcile_frontend())
        async def stop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.addAsyncCleanup(stop)
        return router, frontend

    async def synthesize(self, voice):
        await async_write_event(Event(type='synthesize', data={'text':'Фраза.', 'voice':{'name':voice}}), self.writer)
        self.assertEqual((await self.receive()).type, 'audio-stop')

    async def wait_for_unload(self, frontend):
        for _ in range(120):
            if frontend.pid is None:
                return
            await asyncio.sleep(.025)
        self.fail('shared frontend was not unloaded')

    async def test_mitrokun_survives_stream_then_follows_alisa_only(self):
        router, frontend = await self.use_frontend()
        await self.send('describe')
        self.assertTrue(Info.from_event(await self.receive()).tts)
        await self.send('transcribe')
        await self.send('audio-stop')
        self.assertEqual((await self.receive()).type, 'transcript')
        self.assertIsNotNone(self.stt.pid)
        self.assertIsNone(frontend.pid)
        # A long streaming request reserves the Alisa frontend even between
        # sentence preparation calls, after the acoustic idle period elapses.
        await self.send('synthesize-start')
        self.assertEqual((await self.receive()).type, 'audio-start')
        shared = frontend.pid
        self.assertIsNotNone(shared)
        self.assertEqual(frontend.requests, 0)
        await asyncio.sleep(.8)
        self.assertEqual(frontend.pid, shared)
        await async_write_event(Event(type='synthesize-chunk',data={'text':'Фраза. Далее'}),self.writer)
        self.assertEqual((await self.receive()).payload,b'xx')
        await self.send('synthesize-stop')
        self.assertEqual((await self.receive()).payload,b'xx')
        self.assertEqual((await self.receive()).type,'audio-stop')
        self.assertEqual((await self.receive()).type,'synthesize-stopped')
        await self.synthesize('ru_RU-gigaedge-female')
        self.assertEqual(frontend.pid, shared)
        # End Alisa's lease while GigaEdge is still loaded.
        await router.workers['Alisa'].unload()
        await self.wait_for_unload(frontend)
        self.assertIsNotNone(router.workers['GigaEdge'].pid)
        self.assertIsNotNone(self.stt.pid)
        self.assertEqual(frontend.status()['state'], 'unloaded')
        await self.synthesize('ru_RU-gigaedge-male')
        self.assertIsNone(frontend.pid)
        await self.synthesize('ru_RU-alisa-medium')
        self.assertIsNotNone(frontend.pid)
        self.assertNotEqual(frontend.pid, shared)
        self.assertEqual(frontend.status()['threads'], 2)

    async def test_mitrokun_starts_on_demand_and_follows_alisa_timer(self):
        router, frontend = await self.use_frontend(idle=.08)
        self.assertIsNone(frontend.pid)
        await self.synthesize('ru_RU-gigaedge-female')
        self.assertIsNone(frontend.pid)
        await self.synthesize('ru_RU-alisa-medium')
        self.assertIsNotNone(frontend.pid)
        self.assertFalse(frontend.status()['shared'])
        self.assertNotIn('unload_with_tts', frontend.status())
        await self.wait_for_unload(frontend)
        self.assertIsNone(router.workers['Alisa'].pid)

    async def test_shared_sdk_detach_and_reuse_in_both_directions(self):
        router, frontend = await self.use_frontend(idle=0, profile='gigaedge')
        alisa, giga = router.workers['Alisa'], router.workers['GigaEdge']
        log = Path(str(frontend.socket) + '.transitions')
        await self.synthesize('ru_RU-alisa-medium')
        shared = frontend.pid
        self.assertIsNotNone(shared)
        self.assertIsNone(giga.pid)
        self.assertFalse(log.exists())
        await self.synthesize('ru_RU-gigaedge-female')
        self.assertEqual(giga.pid, shared)
        self.assertEqual(set(frontend.status()['consumers']), {'Alisa', 'GigaEdge'})
        self.assertEqual(log.read_text(), '+')
        # Wait until the route lock is released after the final audio event.
        async with router.lock:
            await giga.unload()
        self.assertEqual(log.read_text(), '+-')
        self.assertIsNone(giga.pid)
        self.assertEqual(frontend.pid, shared)
        self.assertEqual(frontend.status()['consumers'], ['Alisa'])
        await self.synthesize('ru_RU-gigaedge-male')
        self.assertEqual(giga.pid, shared)
        self.assertEqual(log.read_text(), '+-+')
        async with router.lock:
            await alisa.unload()
        self.assertEqual(frontend.status()['consumers'], ['GigaEdge'])
        self.assertEqual(frontend.pid, shared)
        await giga.unload()
        await self.wait_for_unload(frontend)
        self.assertEqual(log.read_text(), '+-+-')
        self.assertEqual(frontend.status()['consumers'], [])

    async def test_zero_timeout_retains_frontend_until_voice_process_exits(self):
        router, frontend = await self.use_frontend(idle=0)
        await self.synthesize('ru_RU-alisa-medium')
        pid = frontend.pid
        self.assertIsNotNone(pid)
        await asyncio.sleep(1.1)
        self.assertEqual(frontend.pid,pid)
        # An abnormal exit of an idle, indefinite-cache voice is detected
        # without an idle timer or a new request.
        proc = router.workers['Alisa'].process
        proc.kill()
        await proc.wait()
        await self.wait_for_unload(frontend)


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
            # Other Assist agents may use Pulsar TTS/STT without extending
            # the idle deadline of our LLM.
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


class LiveSettings(unittest.IsolatedAsyncioTestCase):
    async def test_frontend_switch_waits_and_keeps_other_workers(self):
        import settings
        from live import Runtime
        from web_settings import SettingsControl
        # Exercise 1 -> 3 threads even on a two-core runner. Actual CPU
        # limits, including reduced cgroup quotas, are tested separately.
        self.enterContext(patch.object(settings, 'thread_limit', return_value=4))
        with tempfile.TemporaryDirectory() as d, patch.object(settings, 'CONFIG', Path(d) / 'settings.json'):
            runtime = Runtime(d, None)
            self.addAsyncCleanup(runtime.close)
            cfg = dict(settings.DEFAULTS)
            with patch.object(VoiceRouter, 'prepare_voices') as prepare:
                await runtime.switch(cfg, ({}, None), startup=True)
                await runtime.tts_warmup
                prepare.assert_awaited_once()
            control = SettingsControl(cfg, True, runtime)
            self.addAsyncCleanup(control.close)
            workers = runtime.gateway.workers
            router, frontend = workers['tts'], workers['frontend']

            async def change(**patch):
                control.submit(dict(settings=patch), {'x-pulsar-csrf': control.csrf})
                await control.task
                self.assertEqual(control.result['state'], 'done', control.result)

            async with runtime.gateway.request('tts'):
                task = asyncio.create_task(change(threads=3))
                for _ in range(100):
                    if runtime.gateway.paused:
                        break
                    await asyncio.sleep(.01)
                self.assertEqual(runtime.gateway.paused, {'tts'})
                self.assertIs(workers['frontend'], frontend)
                self.assertFalse(settings.CONFIG.exists())
                async with runtime.gateway.request('stt'):
                    self.assertFalse(task.done())
            await task
            # The shared SDK owns its text and voice sessions together. A
            # thread budget change must replace both sides of that binding.
            self.assertIsNot(router, workers['tts'])
            self.assertIsNot(frontend, workers['frontend'])
            router = workers['tts']
            self.assertEqual(workers['frontend'].threads, 3)
            self.assertTrue(workers['frontend'].shared)
            self.assertIsNone(workers['frontend'].pid)
            frontend = workers['frontend']
            await change(tts_idle=3)
            self.assertIs(frontend, workers['frontend'])
            self.assertIs(router, workers['tts'])
            await change(threads=2)
            self.assertEqual(workers['frontend'].threads, 2)
            self.assertIsNot(router, workers['tts'])
            self.assertIsNot(frontend, workers['frontend'])
            await change(frontend_profile='ruaccent')
            router, frontend = workers['tts'], workers['frontend']
            self.assertFalse(frontend.shared)
            self.assertIsNone(frontend.pid)
            await change(threads=3)
            self.assertIsNot(frontend, workers['frontend'])
            self.assertIsNot(router, workers['tts'])
            router, frontend = workers['tts'], workers['frontend']
            self.assertEqual(frontend.threads, 3)
            await change(frontend_profile='silero')
            self.assertEqual(workers['frontend'].threads, 3)
            self.assertIs(router, workers['tts'])
            self.assertIsNot(frontend, workers['frontend'])
            await change(frontend_profile='gigaedge')
            self.assertIsNot(router, workers['tts'])
            self.assertTrue(workers['frontend'].shared)
            await change(tts=False)
            self.assertFalse(workers)
            await change(tts=True)
            self.assertTrue(Info.from_event(runtime.gateway.info).tts)


if __name__ == '__main__':
    unittest.main()
