"""Fault injection at the real Conversation protocol and telemetry boundaries."""
import asyncio
import contextlib
import io
import os
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock, patch

import diagnostics as diag
import settings
from agent_startup import AgentBridge
from conversation import Reply, respond
from frontend_pipeline import prepare, TIMES, U32, MEASURE, PREVIEW
from gigaedge_conversation import Backend
from ha_assist import Adapter
from wyoming.asr import Transcript

SECRET = 'TOKEN_PRIVATE_VALUE'
PRIVATE = 'private-device'


class Diagnostics(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.log = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.log))
        self.addCleanup(diag.configure, {})
        diag.configure({})

    def test_local_dev_fingerprint(self):
        for channel, revision, expected in [
            ('dev', 'abcd1234' * 8 + '\n', '1.1.3  Dev  abcd1234'),
            ('dev', FileNotFoundError(), '1.1.3  Dev'),
            ('dev', SECRET, '1.1.3  Dev'),
            ('stable', 'abcd1234' * 8, '1.1.3'),
        ]:
            with (self.subTest(channel=channel, revision=revision),
                  patch.dict(os.environ, PULSAR_CHANNEL=channel,
                             PULSAR_BUILD_REVISION='f' * 40, PULSAR_DIAGNOSTIC_BUILD='0'),
                  patch.object(diag.Path, 'read_text', side_effect=['version: "1.1.3"', revision]),
                  patch.object(diag, 'resources', return_value=''),
                  patch.object(diag, 'thread_limit', return_value=2),
                  patch.object(diag, 'block') as block):
                diag.configure({}, startup=True)
                self.assertEqual(block.call_args_list[0].args[1][0], expected)

    async def test_short_reads_and_timeouts(self):
        for stage, header, count, limit in [
                ('ожидание статуса LLM', b'', '2/4', 70),
                ('чтение длины', struct.pack('<I', 1), '2/4', 5),
                ('чтение ответа', struct.pack('<II', 1, 7), '2/7', 5)]:
            for eof in (True, False):
                with self.subTest(stage=stage, eof=eof):
                    reader = asyncio.StreamReader()
                    reader.feed_data(header+b'xx')
                    if eof:
                        reader.feed_eof()
                    bridge = AgentBridge('unused', (), 0)
                    proc = SimpleNamespace(stdout=reader, stdin=Mock(drain=AsyncMock()),
                                           returncode=None, kill=Mock())
                    async def wait():
                        proc.returncode = 74 if eof else -9
                        return proc.returncode
                    proc.wait = wait
                    bridge.process = proc
                    original = bridge.read_exact
                    limits = []
                    async def read(n, timeout):
                        limits.append(timeout)
                        return await original(n, .03)
                    bridge.read_exact = read
                    backend = Backend('.', 2, api=Mock())
                    backend.local = Mock()
                    backend.bridge = bridge
                    with diag.request('conversation') as trace:
                        result = await respond(backend, Transcript(text=SECRET).event())
                    self.assertEqual(result.type, 'not-handled')
                    self.assertEqual(trace.fields['этап'], stage)
                    self.assertEqual(limits[-1], limit)
                    proc.stdin.write.assert_called_once()
                    self.assertIsNone(bridge.process)
                    if eof:
                        self.assertEqual(trace.failure, 'TRUNCATED')
                        self.assertEqual(trace.fields['байт'], count)
                        self.assertEqual(trace.fields['движок'], 'TURN_TIMEOUT')
                    else:
                        self.assertEqual(trace.failure, 'TIMEOUT')
                        self.assertEqual(trace.fields['тайм-аут'], f'{limit} с')
                        self.assertNotIn('сигнал', trace.fields)
        self.assertNotIn(SECRET, self.log.getvalue())

    async def test_mcp_thread_and_redaction(self):
        adapter = Adapter(Mock())
        diag.configure(dict(diagnostics=True))
        with diag.request('conversation') as trace:
            adapter.begin({'device_id': PRIVATE})
            adapter.call = Mock(side_effect=TimeoutError(SECRET))
            result = await asyncio.to_thread(adapter.dispatch, 'tools/call',
                                             {'name': 'script__'+PRIVATE, 'arguments': {'name': SECRET}})
            adapter.end()
        self.assertTrue(result['isError'])
        self.assertEqual((trace.tools, trace.errors), (1, 1))
        self.assertIn('сценарий TIMEOUT', self.log.getvalue())
        self.assertNotIn(PRIVATE, self.log.getvalue())
        self.assertNotIn(SECRET, self.log.getvalue())

    async def test_dialogue_is_independent_and_opt_in(self):
        self.assertFalse(settings.validate({})['diagnostics'])
        self.assertFalse(settings.validate({})['log_dialogues'])
        self.assertFalse(settings.validate({})['log_tts_text'])
        for key in ('diagnostics', 'log_dialogues', 'log_tts_text'):
            with self.assertRaises(settings.SettingsError):
                settings.validate({key: 'false'})
        backend = Mock(ask=AsyncMock(return_value=Reply('Ответ\n'+SECRET, True)))
        event = Transcript(text='Вопрос '+SECRET, context={'device_id': PRIVATE}).event()
        for detail in (False, True):
            diag.configure(dict(diagnostics=detail))
            with diag.request('conversation'):
                await respond(backend, event)
            self.assertNotIn('Вопрос', self.log.getvalue())
            self.assertNotIn('Ответ', self.log.getvalue())
        diag.configure(dict(log_dialogues=True, ha_token=SECRET))
        with diag.request('conversation'):
            await respond(backend, event)
        lines = self.log.getvalue().splitlines()
        self.assertIn('Вопрос [скрыто]', lines[-2])
        self.assertIn('Ответ [скрыто]', lines[-1])
        self.assertNotIn(PRIVATE, self.log.getvalue())
        self.assertNotIn(SECRET, self.log.getvalue())

    async def test_frontend_timing_trailer_is_opt_in(self):
        for detail in (True, False):
            diag.configure(dict(diagnostics=detail))
            stream = asyncio.StreamReader()
            writer = Mock(drain=AsyncMock())
            stream.feed_data(U32.pack(3) + b'abc' + (TIMES.pack(.1, .2, .3) if detail else b''))
            stream.feed_eof()
            @contextlib.asynccontextmanager
            async def connection():
                yield stream, writer
            with diag.request('tts') as trace:
                self.assertEqual(await prepare(SimpleNamespace(connection=connection), 'abc'), 'abc')
            writer.write.assert_called_once_with(U32.pack(3 | (MEASURE if detail else 0))+b'abc')
            self.assertEqual(trace.times.get('ударения'), .3 if detail else None)

    def test_audio_timing_repeat_and_silence(self):
        with diag.request('tts') as trace:
            self.assertIsNone(trace.detector)
        diag.configure(dict(diagnostics=True))
        with diag.request('tts') as trace:
            trace.audio_chunk(bytes(48000))
            self.assertEqual(trace.detector.longest, 0)
            pattern = b''.join(struct.pack('<h', i)*240 for i in range(500, 512))
            trace.audio_chunk(pattern[:100])
            trace.audio_chunk(pattern[100:]+pattern)
            self.assertEqual(trace.detector.longest, 120)
            self.assertLessEqual(len(trace.detector.blocks), 80)
            self.assertLess(len(trace.detector.tail), 480)
        self.assertIn('возможный повтор PCM 120 мс', self.log.getvalue())

    def test_recognition_rtf_and_waits_are_independent(self):
        diag.configure(dict(diagnostics=True))
        with patch.object(diag, 'time') as clock:
            clock.monotonic.return_value = 100
            with diag.request('stt') as trace:
                trace.audio, trace.input_done = 2., 102.
                trace.worker_stats(dict(parts=1, recognition=.25, longest=.25,
                                        stt_queue=3., stt_load_wait=9.))
                clock.monotonic.return_value = 114.25
        log = self.log.getvalue()
        self.assertIn('Распознавание 250 мс   RTF 0.12', log)
        self.assertIn('Ожидание загрузки STT  9000 мс', log)
        self.assertIn('Очередь распознавания  3000 мс', log)
        self.assertIn('После записи  12250 мс', log)
        self.assertNotIn('медленное распознавание', log)

    def test_first_pcm_excludes_input_queue_and_buffer(self):
        trace = diag.Trace('tts')
        trace.started, trace.text_ready, trace.dispatched = 100., 112., 114.
        trace.first = trace.last = 115.75
        trace.worker_stats(dict(synth_started=115., first=115.25))
        lines = trace.speech_lines({}, {})
        self.assertIn('До начала синтеза после отправки  1000 мс', lines)
        self.assertIn('Синтез до первого PCM  250 мс', lines)
        self.assertFalse(any(line.startswith('От отправки до PCM') for line in lines))
        self.assertIn('От PCM до выдачи  500 мс', lines)
        self.assertIn('Первый звук, всего  15750 мс', lines)
        trace.worker_stats(dict(synth_started=110.))
        lines = trace.speech_lines({}, {})
        self.assertIn('От отправки до PCM  1250 мс', lines)
        self.assertFalse(any(line.startswith('Синтез до первого PCM') for line in lines))

    async def test_piper_clock_starts_after_warmup_and_ignores_initial_pauses(self):
        import output_mode
        from wyoming.audio import AudioStart, AudioChunk, AudioStop
        from wyoming.server import AsyncEventHandler
        for speech in (False, True):
            events = []
            async def collect(_, event):
                events.append(event)
            with (patch.object(AsyncEventHandler, 'write_event', collect),
                  patch.object(output_mode, 'time') as clock):
                output_mode.activate(output_mode.ORIGINAL, private=True)
                handler = SimpleNamespace(_pulsar_alisa_speech=speech)
                clock.monotonic.return_value = 103.
                await AsyncEventHandler.write_event(handler, AudioStart(22050, 2, 1).event())
                clock.monotonic.return_value = 103.25
                await AsyncEventHandler.write_event(handler, AudioChunk(22050, 2, 1, bytes(220)).event())
                await AsyncEventHandler.write_event(handler, AudioStop().event())
            stats = events[-1].data['_pulsar_stats']
            self.assertEqual(stats['first'], 103.25)
            self.assertEqual(stats.get('synth_started'), 103. if speech else None)

    def test_short_stretch_and_buffer_risk_are_independent(self):
        for seconds, letters, warning in ((4.70, 13, True), (1.94, 13, False),
                                          (4.70, 56, False), (1.5, 5, False)):
            with diag.request('tts') as trace:
                trace.chars = 13
                trace.prepared('x'*13, '', 'я'*letters)
                trace.audio_chunk(bytes(round(seconds*48000)))
            self.assertEqual('возможно растягивание' in trace.warnings, warning)
        with diag.request('tts') as trace:
            trace.chars = 20
            with patch.object(diag.time, 'monotonic', side_effect=[100, 100.4]):
                trace.audio_chunk(bytes(4800))
                trace.audio_chunk(bytes(4800))
            trace.worker_stats(dict(rate=24000, samples=4800, synth=.25))
        self.assertAlmostEqual(trace.deficit, .3)
        self.assertIn('риск паузы при выдаче', trace.warnings)
        self.assertIn('синтез медленнее воспроизведения', trace.warnings)

    async def test_text_requires_separate_switch_and_has_bounds(self):
        for show in (False, True):
            diag.configure(dict(diagnostics=True, log_dialogues=True, log_tts_text=show))
            stream = asyncio.StreamReader()
            writer = Mock(drain=AsyncMock())
            stream.feed_data(U32.pack(4)+b'done'+TIMES.pack(.1, .2, .3))
            if show:
                stream.feed_data(U32.pack(6)+b'middle')
            stream.feed_eof()
            @contextlib.asynccontextmanager
            async def connection():
                yield stream, writer
            with diag.request('tts') as trace:
                self.assertEqual(await prepare(SimpleNamespace(connection=connection), 'original'), 'done')
                trace.prepared('я'*5000, '', 'я'*5000)
            writer.write.assert_called_once_with(U32.pack(8 | MEASURE | (PREVIEW if show else 0))+b'original')
            for fragment in ('original', 'done', 'middle'):
                self.assertEqual(fragment in self.log.getvalue(), show)
            self.assertLessEqual(max(map(len, self.log.getvalue().splitlines())), 50)
            self.assertLessEqual(self.log.getvalue().count('я'), 1300)
        diag.configure(dict(log_tts_text=True, ha_token=SECRET))
        with diag.request('tts') as trace:
            trace.prepared(SECRET, 'disguised', 'changed')
        for fragment in (SECRET, 'disguised', 'changed'):
            self.assertNotIn(fragment, self.log.getvalue())
        with diag.request('tts') as trace:
            trace.prepared(PRIVATE, '', PRIVATE)
            diag.configure({})
        self.assertNotIn(PRIVATE, self.log.getvalue())

    async def test_real_writer_accumulates_and_gateway_strips_metrics(self):
        import gateway
        import gigaedge_tts as tts
        import output_mode
        from wyoming.server import AsyncEventHandler
        from wyoming.tts import Synthesize, SynthesizeStart, SynthesizeChunk, SynthesizeStop
        from wyoming.event import async_write_event

        for mode, rate in ((output_mode.ORIGINAL, 24000), (output_mode.RESAMPLE, 48000)):
            engine = tts.Engine('unused', 2, 'GigaEdge · мужской', prepared=True)
            engine.bridge.open = engine.bridge.send = AsyncMock()
            engine.bridge.read_u32 = AsyncMock(side_effect=[9600, 0, 9600, 0])
            engine.bridge.read_exact = AsyncMock(return_value=bytes(9600))
            events = []
            async def collect(_, event):
                events.append(event)
            with patch.object(AsyncEventHandler, 'write_event', collect):
                output_mode.activate(mode, private=True)
                handler = tts.handler_factory(engine)(None, None)
                # Segments are gateway chunks. The native SDK deals with all
                # sentence boundaries within each of those chunks itself.
                for part in (SynthesizeStart(), SynthesizeChunk(text='Мама. '),
                             SynthesizeChunk(text='Рама.'), SynthesizeStop()):
                    await handler.handle_event(part.event())
                self.assertEqual(events.pop().type, 'synthesize-stopped')
                request = Synthesize(text='Мама. Рама.').event()
            self.assertEqual(events[-1].type, 'audio-stop')
            stats = events[-1].data['_pulsar_stats']
            self.assertEqual((stats['samples'], stats['segments']), (9600, 2))
            self.assertLessEqual(stats['synth_started'], stats['first'])
            self.assertGreater(stats['synth'], 0)
            reader = asyncio.StreamReader()
            wire = Mock(write=reader.feed_data, drain=AsyncMock(),
                        writelines=lambda parts: reader.feed_data(b''.join(parts)))
            for event in events:
                await async_write_event(event, wire)
            reader.feed_eof()
            @contextlib.asynccontextmanager
            async def connection():
                yield reader, Mock(drain=AsyncMock())
            output = AsyncMock()
            with patch.object(gateway, 'write_client', output), diag.request('tts') as trace:
                await gateway.proxy(SimpleNamespace(connection=connection), request, None, None)
            self.assertEqual(trace.stats['segments'], 2)
            self.assertAlmostEqual(trace.audio, .4)
            self.assertEqual(trace.rate, rate)
            self.assertTrue(all('_pulsar_stats' not in (call.args[0].data or {})
                                for call in output.await_args_list))

    def test_normal_request_is_quiet_and_failure_keeps_oom_delta(self):
        with diag.request('conversation'):
            pass
        self.assertFalse(self.log.getvalue())
        with patch.object(diag.memory, 'container', side_effect=[{'oom_kills': 2}, {'oom_kills': 3}]):
            with diag.request('conversation'):
                diag.process_exit(-9)
                diag.failure(ConnectionError(SECRET))
        self.assertIn('SIGKILL', self.log.getvalue())
        self.assertIn('OOM-kill в контейнере за запрос=1', self.log.getvalue())
        self.assertNotIn(SECRET, self.log.getvalue())


if __name__ == '__main__':
    unittest.main()
