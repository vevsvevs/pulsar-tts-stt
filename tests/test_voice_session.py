"""Check early TTS hints through the real gateway, without sockets or inference."""
import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

from wyoming.asr import Transcribe

import live


VOICE = 'ru_RU-gigaedge-male'


class VoiceSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch('live.gigaam.CACHE', root))
        self.enterContext(patch('live.edge.CACHE', root))
        (root / live.gigaam.MODELS[live.settings.DEFAULTS['stt_model']]).mkdir(parents=True)
        self.enterContext(patch('live.Worker.preload_stt'))
        self.save = self.enterContext(patch('live.settings.save'))
        for name in ('live.model_store.cleanup', 'live.Runtime.discover',
                     'live.diagnostics.configure', 'live.diagnostics.block',
                     'live.diagnostics.emit', 'conversation_worker.ConversationWorker._resume'):
            self.enterContext(patch(name))
        self.voice_only = self.enterContext(patch('assist_session.VoiceSession'))
        self.full = self.enterContext(patch('conversation_worker.AssistSession'))
        self.runtime = live.Runtime(root, 'test-supervisor-token')
        self.gateway = self.runtime.gateway
        self.assertIsNone(self.gateway.voice_session)

    async def asyncTearDown(self):
        if self.runtime is not None:
            await self.runtime.close()

    async def switch(self, *, tts=True, stt=True, conversation=False, **changes):
        cfg = dict(self.runtime.config, tts=tts, stt=stt, conversation=conversation, **changes)
        await self.runtime.switch(cfg, ({}, None))

    async def finish_hints(self):
        await asyncio.gather(*self.gateway.pending_voices.values())
        self.assertFalse(self.gateway.pending_voices)
        self.assertEqual(self.gateway.active['tts'], 0)

    async def test_only_both_speech_services_need_a_standalone_session(self):
        await self.switch(tts=False)
        await self.switch(stt=False)
        self.voice_only.assert_not_called()
        for disabled in ('stt', 'tts'):
            with self.subTest(disabled=disabled):
                session = self.voice_only.return_value = Mock()
                await self.switch()
                self.assertIs(self.runtime.voice_session, session)
                session.start.assert_called_once_with()
                await self.switch(**{disabled: False})
                self.assertIsNone(self.runtime.voice_session)
                session.close.assert_called_once_with()
        self.full.assert_not_called()

    async def test_no_supervisor_no_lookup(self):
        self.runtime.token = None
        await self.switch()
        self.gateway.hint_voice()
        self.assertFalse(self.gateway.pending_voices)
        self.assertIsNone(self.runtime.voice_session)
        self.voice_only.assert_not_called()

    async def test_failed_background_start_keeps_speech_services_available(self):
        self.voice_only.return_value.start.side_effect = RuntimeError('thread unavailable')
        await self.switch()
        self.assertIn('stt', self.gateway.workers)
        self.assertIn('tts', self.gateway.workers)
        self.assertIsNone(self.runtime.voice_session)
        self.gateway.hint_voice()
        self.assertFalse(self.gateway.pending_voices)
        self.voice_only.return_value = Mock()
        await self.switch(log_tts_text=True)
        self.assertIs(self.runtime.voice_session, self.voice_only.return_value)

    async def test_reuse_across_live_changes_and_failed_save(self):
        await self.switch()
        session = self.runtime.voice_session
        await self.switch(stt_prepack=True)
        await self.switch(log_tts_text=True)
        self.save.side_effect = OSError('disk full')
        with self.assertRaises(OSError):
            await self.switch(stt=False)
        self.voice_only.assert_called_once_with('test-supervisor-token')
        session.start.assert_called_once_with()
        session.close.assert_not_called()
        self.assertIs(self.runtime.voice_session, session)
        await self.runtime.close()
        self.runtime = None
        session.close.assert_called_once_with()
        self.assertIsNone(self.gateway.voice_session)

    async def test_switch_ownership_without_overlapping_sessions(self):
        events = Mock()
        self.voice_only.side_effect = [events.first, events.second]
        self.full.return_value = events.agent
        await self.switch()
        await self.switch(conversation=True)
        agent = self.gateway.workers['conversation']
        self.assertIs(self.runtime.voice_session, agent.api)
        await self.switch(conversation=True, tts=False)
        self.assertIsNone(self.runtime.voice_session)
        self.assertIsNone(agent.hint_voice)
        await self.switch(conversation=True)
        self.assertIs(self.runtime.voice_session, agent.api)
        await self.switch()
        self.assertIs(self.runtime.voice_session, events.second)
        self.assertEqual(events.method_calls, [
            call.first.start(), call.first.close(), call.agent.start(),
            call.agent.close(), call.second.start()])

    async def test_agent_intent_prefetch_without_local_stt_does_not_wake_llm(self):
        await self.switch(conversation=True, stt=False)
        agent = self.gateway.workers['conversation']
        router = self.gateway.workers['tts']
        router.prefetch = AsyncMock()
        agent.api.resolve_voice.return_value = ('male', VOICE)
        intent = {'conversation_id': 'turn-1', 'device_id': 'device-1'}
        agent.hint_voice(intent=intent)
        await self.finish_hints()
        agent.api.resolve_voice.assert_called_once_with(intent)
        router.prefetch.assert_awaited_once_with(VOICE, recording=None)
        self.assertIsNone(agent.timer)
        self.assertIsNone(agent.pid)
        self.assertEqual(agent.requests, 0)
        self.voice_only.assert_not_called()
        await self.runtime.close()
        self.runtime = None
        agent.api.close.assert_called_once_with()
        self.assertIsNone(self.gateway.voice_session)

    async def test_wyoming_recording_hints_without_conversation_worker(self):
        await self.switch()
        self.assertNotIn('conversation', self.gateway.workers)
        self.full.assert_not_called()
        session = self.runtime.voice_session
        session.resolve_voice.return_value = ('male', VOICE)
        router = self.gateway.workers['tts']
        router.prefetch = AsyncMock()
        recording = self.gateway.workers['stt']
        event = Transcribe(language='ru').event()
        writer = Mock(wait_closed=AsyncMock())
        with patch('gateway.async_read_event', AsyncMock(side_effect=[event, None])), \
                patch('gateway.proxy', new_callable=AsyncMock) as proxy:
            await self.gateway.handle(None, writer)
        await self.finish_hints()
        proxy.assert_awaited_once_with(recording, event, None, writer)
        session.resolve_voice.assert_called_once_with(None)
        router.prefetch.assert_awaited_once_with(VOICE, recording=recording)
        self.assertEqual(self.gateway.active['conversation'], 0)

    async def test_missed_lookup_does_not_guess_or_disable_next_hint(self):
        await self.switch()
        router = self.gateway.workers['tts']
        router.prefetch = AsyncMock()
        lookup = self.runtime.voice_session.resolve_voice
        lookup.side_effect = [(None, None), TimeoutError(), ('male', VOICE)]
        for _ in range(2):
            self.gateway.hint_voice()
            await self.finish_hints()
            router.prefetch.assert_not_awaited()
        self.gateway.hint_voice()
        await self.finish_hints()
        router.prefetch.assert_awaited_once()

    async def test_overlapping_recordings_skip_ambiguous_prefetch(self):
        await self.switch()
        router = self.gateway.workers['tts']
        router.prefetch = AsyncMock()
        lookup = self.runtime.voice_session.resolve_voice
        lookup.return_value = ('male', VOICE)
        async with self.gateway.request('stt'):
            self.gateway.hint_voice()
            async with self.gateway.request('stt'):
                self.gateway.hint_voice()
                await self.finish_hints()
        lookup.assert_called_once_with(None)
        router.prefetch.assert_not_awaited()

    async def test_late_hint_dropped_on_shutdown_or_session_change(self):
        await self.switch()
        router = self.gateway.workers['tts']
        router.prefetch = AsyncMock()
        original = self.runtime.voice_session
        loop = asyncio.get_running_loop()
        for shutdown in (False, True):
            started = asyncio.Event()
            release = threading.Event()

            def lookup(intent):
                loop.call_soon_threadsafe(started.set)
                release.wait(3)
                return 'male', VOICE

            original.resolve_voice.side_effect = lookup
            self.gateway.hint_voice()
            try:
                await asyncio.wait_for(started.wait(), 2)
                if shutdown:
                    await self.runtime.close()
                    self.runtime = None
                else:
                    self.gateway.voice_session = Mock()
            finally:
                release.set()
            await self.finish_hints()
            router.prefetch.assert_not_awaited()
            if not shutdown:
                self.gateway.voice_session = original
        original.close.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
