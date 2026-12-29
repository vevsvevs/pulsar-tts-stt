"""Protocol compatibility of the future native backend, with no HA actions."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from conversation import Reply, handler_factory, program
from conversation_worker import ConversationWorker
from gateway import information
from wyoming.asr import Transcript
from wyoming.handle import Handled, NotHandled
from wyoming.info import Info


class StartupStatus(unittest.IsolatedAsyncioTestCase):
    async def test_native_pid_visible_during_handshake_without_early_ownership(self):
        worker = ConversationWorker('.', 60, '.', 1, ('female', 'formal'), 'test', {})
        process = Mock(pid=47, returncode=None)

        async def open_bridge():
            worker.backend.bridge = Mock(process=process)
            status = worker.status()
            self.assertEqual((status['pid'], status['state']), (47, 'loading'))
            self.assertIsNone(worker.pid)
            self.assertIsNone(status['startup_seconds'])
            process.returncode = 1
            self.assertIsNone(worker.status()['pid'])
            raise RuntimeError('handshake failed')

        with patch.object(worker.backend, 'open', open_bridge):
            with self.assertRaisesRegex(RuntimeError, 'handshake failed'):
                await worker._open()
        self.assertEqual(worker.status()['state'], 'unloaded')
        self.assertIsNone(worker.status()['pid'])


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def test_reply_context_and_discovery(self):
        backend = type('Backend', (), {})()
        backend.ask = AsyncMock(return_value=Reply('Какую комнату?', True, True))
        handler = handler_factory(backend)(asyncio.StreamReader(), None)
        handler.write_event = AsyncMock()
        context = {'conversation_id': 'one', 'device_id': 'test-device'}
        self.assertTrue(await handler.handle_event(Transcript('Включи свет', language='ru', context=context).event()))
        backend.ask.assert_awaited_once_with('Включи свет', context)
        result = Handled.from_event(handler.write_event.await_args.args[0])
        self.assertTrue(result.continue_conversation)
        self.assertEqual(result.text, 'Какую комнату?')
        for channel, suffix in (('stable', ''), ('dev', ' Dev')):
            with self.subTest(channel=channel), patch.dict(os.environ, PULSAR_CHANNEL=channel):
                info = Info.from_event(information(True, None, program()))
                self.assertEqual(info.tts[0].name, 'Pulsar TTS' + suffix)
                self.assertEqual(info.handle[0].name, 'Pulsar Conversation' + suffix)
                self.assertTrue(info.handle[0].supports_home_control)
        self.assertFalse(Info.from_event(information(False, None)).handle)

    async def test_disabled_language_and_failed_backend(self):
        backend = type('Backend', (), {})()
        backend.ask = AsyncMock(side_effect=RuntimeError('test secret'))
        handler = handler_factory(backend)(asyncio.StreamReader(), None)
        handler.write_event = AsyncMock()
        await handler.handle_event(Transcript('Switch lights', language='en').event())
        backend.ask.assert_not_called()
        self.assertTrue(NotHandled.is_type(handler.write_event.await_args.args[0].type))
        with self.assertLogs('pulsar.conversation', level='ERROR') as log:
            await handler.handle_event(Transcript('Включи свет', language='ru').event())
        self.assertNotIn('secret', str(log.output))
        self.assertTrue(NotHandled.is_type(handler.write_event.await_args.args[0].type))


if __name__ == '__main__':
    unittest.main()
