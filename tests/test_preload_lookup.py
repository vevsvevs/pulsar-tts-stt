"""HA 2026.12 event shapes, using no real HA credentials or recorded traces."""
import json
import unittest
from unittest.mock import Mock, patch

from assist_session import AssistSession, DEBUG, PIPELINES, VoiceSession
import ha_discovery


ENTRY = 'pulsar_verified'
STT = 'stt.renamed'
TTS = 'tts.renamed'
AGENT = 'conversation.renamed'
VOICE = 'ru_RU-gigaedge-male'
MISS = (None, None)
SPARSE = 'config/entity_registry/get_entries'


def event(kind, **data):
    return {'type': kind, 'data': data}


class PreloadLookup(unittest.TestCase):
    def setUp(self):
        state = patch.object(ha_discovery, 'read_state', return_value={'entry_id': ENTRY})
        self.state = state.start()
        self.addCleanup(state.stop)
        self.api = AssistSession('supervisor', None, None)
        self.api.ws = Mock()
        self.api.ws.gettimeout.return_value = 5
        self.api.serial = 0
        self.api.recv = self.reply
        self.entries = {key: dict(platform='wyoming', entity_id=key, config_entry_id=ENTRY)
                        for key in (STT, TTS, AGENT)}
        self.api.registries['entity'] = list(self.entries.values())
        self.ctx = dict(conversation_id='same', device_id='speaker', satellite_id='assist_satellite.a')
        self.pipes = {'a': dict(id='a', stt_engine=STT, tts_engine=TTS, conversation_engine=AGENT,
                                tts_voice=VOICE)}
        self.runs = {'first': ('a', self.recording('a'))}
        self.events = self.runs['first'][1]
        self.requests = []

    @staticmethod
    def recording(pid):
        return [event('run-start', pipeline=pid, conversation_id='same',
                      tts_output={'url': '/test', 'stream_response': True}),
                event('stt-start', engine=STT)]

    def reply(self):
        req = json.loads(self.api.ws.send.call_args.args[0])
        self.requests.append(req['type'])
        if req['type'] == PIPELINES:
            data = dict(pipelines=list(self.pipes.values()))
        elif req['type'] == SPARSE:
            self.requested = req['entity_ids']
            data = {key: self.entries.get(key) for key in self.requested}
        elif req['type'] == 'config/entity_registry/list':
            data = list(self.entries.values())
        elif req['type'] == 'homeassistant/expose_entity/list':
            data = {'exposed_entities': {}}
        elif req['type'] == DEBUG+'list':
            data = dict(pipeline_runs=[dict(timestamp=i, pipeline_run_id=k)
                                       for i, (k, (p, _)) in enumerate(self.runs.items())
                                       if p == req['pipeline_id']])
        else:
            data = dict(events=self.runs[req['pipeline_run_id']][1])
        return dict(id=req['id'], type='result', success=True, result=data)

    def voice_only(self):
        self.pipes['a']['conversation_engine'] = 'conversation.home_assistant'
        del self.entries[AGENT]
        self.api = VoiceSession('supervisor')
        session = unittest.mock.MagicMock()
        session.__enter__.return_value = (Mock(), self.reply)
        self.api._session = Mock(return_value=session)
        self.api._sync()
        self.addCleanup(self.api.close)
        self.api.ws.gettimeout.return_value = 5

    def test_voice_only_no_catalog_or_agent(self):
        self.voice_only()
        self.api.ws.send.assert_not_called()
        for voice, gender in [(VOICE, 'male'), ('ru_RU-alisa-medium', 'female')]:
            self.pipes['a']['tts_voice'] = voice
            self.assertEqual(self.api.resolve_voice(), (gender, voice))
            self.assertEqual(self.requested, [STT, TTS])
        self.assertEqual(self.api.resolve_voice(self.ctx), MISS)
        self.assertEqual(self.requests, [PIPELINES, SPARSE, DEBUG+'list', DEBUG+'get'] * 2)
        self.api._session.assert_called_once()

    def test_voice_only_reconnect_drops_old_run_ids(self):
        self.voice_only()
        self.events.append(event('run-end'))
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.assertTrue(self.api.stt_finished)
        self.api.recv = Mock(side_effect=ConnectionResetError)
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.assertTrue(self.api._needs_sync())
        self.assertFalse(self.api.stt_finished)
        self.api._session.return_value.__exit__.assert_called_once()
        self.events.pop()
        self.requests.clear()
        self.api._sync()
        self.assertEqual(self.api.connections, 2)
        self.assertEqual(self.api.resolve_voice(), ('male', VOICE))
        self.assertEqual(self.requests, [PIPELINES, SPARSE, DEBUG+'list', DEBUG+'get'])

    def test_voice_only_rechecks_ownership(self):
        self.voice_only()
        self.assertEqual(self.api.resolve_voice(), ('male', VOICE))
        for key in (STT, TTS):
            for delta in (dict(config_entry_id='other_app'), dict(platform='other'),
                          dict(disabled_by='user'), dict(entity_id='renamed')):
                with patch.dict(self.entries[key], delta):
                    self.assertEqual(self.api.resolve_voice(), MISS)
        del self.entries[TTS]
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.assertEqual(self.requests.count(DEBUG+'get'), 1)

    def test_voice_only_skips_unverified_and_ambiguous(self):
        self.voice_only()
        self.state.return_value = {}
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.api.ws.send.assert_not_called()
        self.state.return_value = {'entry_id': ENTRY}
        self.pipes['b'] = dict(self.pipes['a'], id='b', tts_engine='tts.external')
        self.runs['second'] = 'b', self.recording('b')
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.runs['second'][1].append(event('stt-end'))
        self.assertEqual(self.api.resolve_voice(), ('male', VOICE))
        self.state.side_effect = [{'entry_id': ENTRY}, {'entry_id': 'other_app'}]
        self.assertEqual(self.api.resolve_voice(), MISS)

    def test_voice_only_incomplete_registry_answer_is_inconclusive(self):
        self.voice_only()
        self.pipes['b'] = dict(self.pipes['a'], id='b', stt_engine='stt.second')

        def incomplete():
            response = self.reply()
            if self.requests[-1] == SPARSE:
                del response['result']['stt.second']
            return response

        self.api.recv = incomplete
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.assertEqual(self.requests, [PIPELINES, SPARSE])

    def test_voice_only_no_synthesis_or_insufficient_permissions(self):
        self.voice_only()
        self.pipes['a']['tts_engine'] = None
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.assertEqual(self.requests, [PIPELINES, SPARSE])
        self.api.recv = lambda: dict(id=self.api.serial, type='result', success=False)
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.assertIsNotNone(self.api.ws)

    def test_recording_then_intent_same_run(self):
        self.assertEqual(self.api.resolve_voice(), ('male', VOICE))
        self.state.assert_called_with(ha_discovery.STATE)
        self.assertEqual(self.requests, [PIPELINES, DEBUG+'list', DEBUG+'get'])
        self.events.append(event('stt-end'))
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.events.append(event('intent-start', engine=AGENT, **self.ctx))
        self.assertEqual(self.api.resolve_voice(self.ctx), ('male', VOICE))
        self.assertEqual(self.api.resolve_voice(dict(self.ctx, device_id='other')), MISS)
        self.pipes['a']['tts_voice'] = 'ru_RU-alisa-medium'
        self.assertEqual(self.api.resolve_voice(self.ctx), ('female', 'ru_RU-alisa-medium'))
        self.events.append(event('intent-end'))
        self.assertEqual(self.api.resolve_voice(self.ctx), MISS)
        self.api.ws.settimeout.assert_called_with(5)

    def test_missing_stt_or_later_stage(self):
        for kind in ('stt-end', 'error', 'intent-start', 'intent-end', 'tts-start', 'tts-end', 'run-end'):
            with self.subTest(kind=kind):
                self.runs['first'] = 'a', self.events+[event(kind)]
                self.assertEqual(self.api.resolve_voice(), MISS)
                self.api.finished.clear()
        self.runs['first'] = 'a', self.events[:1]
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.runs['first'] = 'a', self.events
        self.events[1]['data']['engine'] = 'stt.external'
        self.assertEqual(self.api.resolve_voice(), MISS)

    def test_two_live_recordings_even_with_one_external_tts(self):
        self.pipes['b'] = dict(self.pipes['a'], id='b')
        self.runs['second'] = 'b', self.recording('b')
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.pipes['b']['tts_engine'] = 'tts.external'
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.runs['second'][1].append(event('stt-end'))
        self.assertEqual(self.api.resolve_voice(), ('male', VOICE))

    def test_explicit_voice_and_tts_stage_required(self):
        for voice in (None, '', 'not-ours'):
            self.pipes['a']['tts_voice'] = voice
            self.assertEqual(self.api.resolve_voice(), MISS)
        self.pipes['a']['tts_voice'] = VOICE
        del self.events[0]['data']['tts_output']
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.events.append(event('intent-start', engine=AGENT, **self.ctx))
        self.assertEqual(self.api.resolve_voice(self.ctx), ('male', None))

    def test_exact_binding_for_both_engines_and_same_ha(self):
        for key in (TTS, STT):
            for delta in (dict(config_entry_id=None), dict(config_entry_id='other_app'),
                          dict(disabled_by='user'), dict(platform='other')):
                with patch.dict(self.entries[key], delta):
                    self.assertEqual(self.api.resolve_voice(), MISS)
        for state in ({}, {'entry_id': ''}, {'entry_id': 'other_app'}):
            self.state.return_value = state
            self.assertEqual(self.api.resolve_voice(), MISS)
        self.api.ws.send.assert_not_called()
        self.state.return_value = {'entry_id': ENTRY}
        self.api.origin = object()
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.api.ws.send.assert_not_called()
        self.events.append(event('intent-start', engine=AGENT, **self.ctx))
        self.assertEqual(self.api.resolve_voice(self.ctx), ('male', None))
        self.api.origin = None
        for key in (AGENT, TTS):
            with patch.dict(self.entries[key], config_entry_id='another'):
                self.assertEqual(self.api.resolve_voice(self.ctx), ('male', None))

    def test_registry_or_discovery_changes_in_flight(self):
        self.state.side_effect = [{'entry_id': ENTRY}, {'entry_id': 'another'}]
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.state.side_effect = None

        def invalidate():
            self.api.registries.pop('entity', None)
            return self.reply()

        self.api.recv = invalidate
        self.assertEqual(self.api.resolve_voice(), MISS)

    def test_entity_update_refreshes_voice_before_next_intent(self):
        api = self.api
        api.registry_ids = {42: 'entity'}
        api.registries.update(area=[], device=[])
        self.assertEqual(api.resolve_voice(), ('male', VOICE))
        self.assertFalse(api._needs_sync())
        api._event(dict(id=42, event=dict(event_type='entity_registry_updated',
                                         data=dict(action='update', entity_id='light.desk'))))
        self.assertTrue(api._needs_sync())
        api._sync()  # Background pump, before any conversation snapshot.
        self.assertFalse(api._needs_sync())
        self.assertEqual(api.registry_reads, 1)
        self.assertEqual(api.resolve_voice(), ('male', VOICE))
        self.assertNotIn(SPARSE, self.requests)

    def test_recording_during_registry_refresh_uses_only_assist_entities(self):
        self.api.registries.clear()
        self.assertEqual(self.api.resolve_voice(), ('male', VOICE))
        self.assertEqual(self.requested, [STT, TTS])
        self.assertEqual(self.requests, [PIPELINES, SPARSE, DEBUG+'list', DEBUG+'get'])
        self.assertNotIn('entity', self.api.registries)
        self.entries[TTS]['config_entry_id'] = 'another_app'
        result = self.api.lookup_voice()
        self.assertIsNone(result.voice)
        self.assertFalse(result.retry)

    def test_registry_changes_during_targeted_lookup_discard_voice(self):
        self.api.registries.clear()
        self.api.registry_ids = {42: 'entity'}

        def invalidate():
            response = self.reply()
            if self.requests[-1] == DEBUG+'get':
                self.api._event(dict(id=42, event={}))
            return response

        self.api.recv = invalidate
        result = self.api.lookup_voice()
        self.assertIsNone(result.voice)
        self.assertTrue(result.retry)

    def test_busy_is_transient_but_conflict_and_denial_are_not(self):
        with self.api.lock:
            self.assertTrue(self.api.lookup_voice().retry)
        self.runs['second'] = 'a', self.recording('a')
        result = self.api.lookup_voice()
        self.assertIsNone(result.voice)
        self.assertFalse(result.retry)
        self.api.recv = lambda: dict(id=self.api.serial, type='result', success=False)
        result = self.api.lookup_voice()
        self.assertIsNone(result.voice)
        self.assertFalse(result.retry)

    def test_two_full_histories_can_be_resolved_on_retry(self):
        self.pipes['b'] = dict(self.pipes['a'], id='b')
        self.runs.clear()
        for index in range(19):
            pid = 'ab'[index % 2]
            self.runs[str(index)] = pid, self.recording(pid)+[event('run-end')]
        self.runs['active'] = 'b', self.recording('b')
        result = self.api.lookup_voice()
        self.assertIsNone(result.voice)
        self.assertTrue(result.retry)
        self.assertEqual(self.requests.count(DEBUG+'get'), 12)
        self.assertEqual(self.api.resolve_voice(), ('male', VOICE))

    def test_incomplete_search_never_preloads(self):
        # Two pipelines with individually valid, bounded debug histories.
        self.pipes['b'] = dict(self.pipes['a'], id='b')
        for index in range(13):
            pid = 'ab'[index % 2]
            self.runs[str(index)] = pid, self.recording(pid)+[event('run-end')]
        self.runs['newest'] = 'b', self.recording('b')
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.assertEqual(self.requests.count(DEBUG+'get'), 12)
        self.assertEqual(self.api.resolve_voice(), MISS)  # older live recording now visible

    def test_late_complete_response_is_ignored(self):
        with patch('assist_session.time.monotonic', return_value=1) as clock:
            def slow_reply():
                result = self.reply()
                if self.requests[-1] == DEBUG+'get':
                    clock.return_value += .16
                return result

            self.api.recv = slow_reply
            self.assertEqual(self.api.resolve_voice(), MISS)
            self.assertIsNotNone(self.api.ws)
            self.api.ws.settimeout.assert_called_with(5)

    def test_contended_or_denied_is_optional(self):
        with self.api.lock:
            self.assertEqual(self.api.resolve_voice(), MISS)
        self.api.ws.send.assert_not_called()
        self.api.recv = lambda: dict(id=self.api.serial, type='result', success=False)
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.assertIsNotNone(self.api.ws)
        self.api.ws.settimeout.assert_called_with(5)
        self.api.recv = Mock(side_effect=TimeoutError)
        self.assertEqual(self.api.resolve_voice(), MISS)
        self.assertIsNone(self.api.ws)


if __name__ == '__main__':
    unittest.main()
