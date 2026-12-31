"""Pure checks before model builds, with no external network."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import settings
from frontend_pipeline import SentenceBuffer
from web_settings import SettingsControl

class TestSettings(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(settings, 'thread_limit', return_value=4))

    def test_speech_process_options_round_trip_independently(self):
        with tempfile.TemporaryDirectory() as d, patch.object(settings, 'CONFIG', Path(d)/'app.json'):
            settings.CONFIG.write_text('{"tts_idle":1,"stt_idle":2}')
            control = SettingsControl(settings.load(), True, None)
            for name in ('tts_keep_processes', 'stt_keep_processes'):
                self.assertIs(control.value[name], False)
                self.assertIs(settings.validate({}, legacy=True)[name], False)
                for bad in (0, 1, None, 'true', [], {}):
                    with self.assertRaises(settings.SettingsError):
                        control.validate({'settings': {name: bad}})
            with self.assertRaises(settings.SettingsError):
                control.validate({'settings': {'conversation_keep_processes': True}})
            for tts, stt in ((True, False), (False, True), (True, True)):
                patch_value = dict(tts_keep_processes=tts, stt_keep_processes=stt)
                settings.save(control.validate({'settings': patch_value}))
                control = SettingsControl(settings.load(), True, None)
                settings.save(control.validate({'settings': {'tts_idle': 0, 'stt_idle': 0}}))
                saved = settings.public(settings.load())
                for name, enabled in patch_value.items():
                    self.assertIs(saved[name], enabled)

    def test_frontend_lifecycle_defaults_validation_and_migration(self):
        for cfg in ({}, {'threads': 5}, {'frontend_accent':'gigaedge'}, {'frontend_profile':'auto'}):
            value = settings.validate(cfg, legacy=True)
            self.assertEqual(value['frontend_profile'], 'gigaedge')
            self.assertEqual(value['gigaedge_frontend_profile'], 'gigaedge')
            self.assertNotIn('frontend_threads', value)
            self.assertEqual(value['tts_idle'], 0)
            self.assertEqual(value['conversation_idle'], 1)
            self.assertNotIn('frontend_unload_with_tts', value)
        for profile in ('auto', 'gigaedge', 'ruaccent', 'silero'):
            for flag in (True, False):
                legacy = dict(tts_idle=7, threads=2, frontend_threads=4, frontend_profile=profile,
                              frontend_unload_with_tts=flag)
                with self.subTest(profile=profile,flag=flag):
                    value = settings.validate(legacy,legacy=True)
                    self.assertEqual(value['frontend_profile'], 'gigaedge' if profile=='auto' else profile)
                    self.assertEqual(value['gigaedge_frontend_profile'], 'gigaedge')
                    self.assertEqual(value['threads'], 2)
                    self.assertNotIn('frontend_threads', value)
                    self.assertEqual(value['tts_idle'], 7)
                    self.assertNotIn('frontend_unload_with_tts',value)
        for patch_value in ({'frontend_threads':2}, {'frontend_threads':0}, {'frontend_threads':17},
                            {'frontend_threads':True}, {'frontend_unload_with_tts':False}):
            with self.assertRaises(settings.SettingsError):
                settings.validate(patch_value)

    def test_retired_frontend_threads_never_override_tts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('CONFIG', 'LEGACY', 'LEGACY_REPLACEMENTS'):
            self.enterContext(patch.object(settings, name, root / name))
        for path in (settings.CONFIG, settings.LEGACY):
            for old in (1, 0, 99, 'invalid', False, None, [], {}):
                with self.subTest(path=path.name, old=old):
                    previous = dict(threads=3, frontend_threads=old, stt_threads=2,
                                    conversation_threads=4, frontend_profile='silero')
                    path.write_text(json.dumps(previous))
                    cfg = settings.load()
                    self.assertEqual(settings.read(path), previous)
                    self.assertNotIn('frontend_threads', settings.load(path))
                    self.assertEqual((cfg['threads'], cfg['stt_threads'], cfg['conversation_threads']),
                                     (3, 2, 4))
                    self.assertEqual(cfg['frontend_profile'], 'silero')
                    self.assertEqual(cfg['gigaedge_frontend_profile'], 'gigaedge')
                    self.assertNotIn('frontend_threads', cfg)
                    settings.save(cfg)
                    self.assertNotIn('frontend_threads', settings.read(settings.CONFIG))
                    self.assertEqual(settings.load(), cfg)
                    settings.CONFIG.unlink()

    def test_empty_ha_schema_imports_persisted_options_before_reset(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with patch.object(settings,'CONFIG',root/'config.json'), patch.object(settings,'LEGACY',root/'options.json'), patch.object(settings,'LEGACY_REPLACEMENTS',root/'replace.json'), patch('settings.http.client.HTTPConnection') as conn:
                # Supervisor's empty schema removes every old field from
                # options.json, but self/info still contains the user values.
                settings.LEGACY.write_text('{}')
                response = conn.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = b'{"data":{"options":{"threads":4,"frontend_threads":"invalid","stt":true,"stt_idle":9}}}'
                cfg = settings.load(supervisor_token='test-supervisor')
                conn.return_value.request.assert_called_once_with('GET','/addons/self/info',headers={'Authorization':'Bearer test-supervisor'})
                self.assertEqual((cfg['threads'], cfg['stt'], cfg['stt_idle']), (4, True, 9))
                self.assertNotIn('frontend_threads', cfg)
                self.assertFalse(settings.CONFIG.exists())
                def reset(*args, **kwargs):
                    self.assertEqual(settings.load()['threads'],4)
                    self.assertEqual(args,('POST','/addons/self/options'))
                conn.return_value.request.side_effect = reset
                response.read.return_value = b'{"result":"ok"}'
                settings.migrate_supervised(cfg,'test-supervisor')
                self.assertEqual(settings.load()['stt_idle'],9)
                self.assertFalse(settings.LEGACY.exists())
                self.assertTrue(settings.CONFIG.is_file())
                self.assertNotIn('frontend_threads', settings.read(settings.CONFIG))

    def test_empty_ha_schema_unavailable_import_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with patch.object(settings,'CONFIG',root/'config.json'), patch.object(settings,'LEGACY',root/'options.json'), patch('settings.http.client.HTTPConnection') as conn:
                settings.LEGACY.write_text('{}')
                response = conn.return_value.getresponse.return_value
                response.status = 403
                with self.assertRaises(settings.SettingsError):
                    settings.load(supervisor_token='test-supervisor')
                self.assertFalse(settings.CONFIG.exists())
                self.assertTrue(settings.LEGACY.is_file())
                conn.return_value.request.assert_called_once()

    def test_migration_save_redaction(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with patch.object(settings,'CONFIG',root/'config.json'), patch.object(settings,'LEGACY',root/'options.json'), patch.object(settings,'LEGACY_REPLACEMENTS',root/'replace.json'):
                settings.LEGACY.write_text('{"stt_model":"v4_e2e_rnnt","mode":"native","threads":3,"ha_url":"http://ha:8123","ha_token":"private"}')
                settings.LEGACY_REPLACEMENTS.write_text('[{"heard":"роба рок","replace_with":"Roborock"}]')
                value=settings.load()
                self.assertEqual(value['stt_model'], 'GigaAM v4 E2E RNN-T')
                self.assertEqual(value['threads'],3)
                self.assertEqual(len(value['stt_replacements']),1)
                control=SettingsControl(value,False,None,token_path=root/'admin')
                self.assertFalse(control.allowed({}))
                self.assertTrue(control.allowed({'authorization':'Bearer '+control.admin}))
                self.assertNotIn('ha_token',control.view()['settings'])
                with self.assertRaises(PermissionError):
                    control.submit({'settings':{'tts':False}}, {})
                with self.assertRaises(settings.SettingsError):
                    control.submit({'settings':{'threads':0}}, {'x-pulsar-csrf':control.csrf})
                settings.save(control.validate({'settings':{'tts':False,'stt_replacements':[]}}))
                new=settings.load()
                self.assertFalse(new['tts'])
                self.assertEqual(new['ha_token'],'private')
                self.assertEqual(new['stt_replacements'],[])
                self.assertEqual(settings.CONFIG.stat().st_mode & 0o777, 0o600)
    def test_token_edit_and_clear(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with patch.object(settings,'CONFIG',root/'config.json'):
                cfg=dict(settings.DEFAULTS,ha_url='http://ha:8123',ha_token='original')
                control=SettingsControl(cfg,True,None)
                headers={'x-pulsar-csrf':control.csrf}
                self.assertEqual(control.submit({'settings':{'tts':True}},headers)['state'], 'unchanged')
                settings.save(control.validate({'settings':{'ha_token':'replacement'}}))
                self.assertEqual(settings.load()['ha_token'],'replacement')
                control=SettingsControl(settings.load(),True,None)
                settings.save(control.validate({'settings':{'ha_token':''}}))
                new=settings.load()
                self.assertEqual(new['ha_token'],'')
                self.assertEqual(new['ha_url'],'http://ha:8123')
                self.assertFalse(settings.public(new)['ha_token_set'])
                self.assertNotIn('ha_token',settings.public(new))

    def test_supervisor_options_migration(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with patch.object(settings,'CONFIG',root/'config.json'), patch.object(settings,'LEGACY',root/'options.json'), patch.object(settings,'LEGACY_REPLACEMENTS',root/'replace.json'), patch('settings.http.client.HTTPConnection') as conn:
                settings.LEGACY.write_text('{"threads":4,"ha_url":"http://ha:8123","ha_token":"migration-secret"}')
                initial=settings.load()
                def reset(*args,**kwargs):
                    self.assertTrue(settings.CONFIG.is_file())
                    self.assertEqual(settings.load()['ha_token'],'migration-secret')
                    self.assertEqual(args,('POST','/addons/self/options'))
                    self.assertEqual(kwargs['body'],'{"options":{}}')
                conn.return_value.request.side_effect=reset
                response=conn.return_value.getresponse.return_value
                response.status=403
                response.read.return_value=b'{"result":"error"}'
                settings.migrate_supervised(initial,'test-supervisor')
                self.assertTrue(settings.LEGACY.exists())
                self.assertEqual(settings.load()['threads'],4)
                response.status=200
                response.read.return_value=b'{"result":"ok"}'
                settings.migrate_supervised(settings.load(),'test-supervisor')
                self.assertFalse(settings.LEGACY.exists())
                self.assertEqual(settings.load()['ha_token'],'migration-secret')
                self.assertEqual(settings.CONFIG.stat().st_mode & 0o777, 0o600)
                conn.reset_mock()
                settings.migrate_supervised(settings.load(),'test-supervisor')
                conn.assert_not_called()

    def test_supervisor_migration_save_failure_preserves_legacy(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with patch.object(settings,'CONFIG',root/'config.json'), patch.object(settings,'LEGACY',root/'options.json'), patch('settings.save',side_effect=OSError), patch('settings.http.client.HTTPConnection') as conn:
                settings.LEGACY.write_text('{"threads":3}')
                settings.migrate_supervised(dict(settings.DEFAULTS, threads=3),'test-supervisor')
                self.assertTrue(settings.LEGACY.exists())
                conn.assert_not_called()

    def test_profile_choices_and_retired_controls(self):
        control = SettingsControl(settings.validate({}), True, None)
        profiles = control.view()['choices']['frontend_profiles']
        self.assertEqual(tuple(profiles), ('gigaedge', 'ruaccent', 'silero'))
        self.assertEqual([v['label'] for v in profiles.values()],
                         ['GigaEdge', 'Mitrokun · RUAccent Small', 'Mitrokun · Silero Stress'])
        self.assertTrue(all(v['hint'] for v in profiles.values()))
        for field in ('frontend_profile', 'gigaedge_frontend_profile'):
            self.assertEqual(control.value[field], 'gigaedge')
            for bad in ('auto', 'automatic', 'pulsar', 'medium', None, [], {}, 1, True):
                with self.assertRaises(settings.SettingsError):
                    control.validate({'settings': {field: bad}})
        for value in ({'frontend_stress':'gigaedge'}, {'frontend_accent':'silero'},
                      {'frontend_accent':'medium'}, {'frontend_normalizer':'pulsar'},
                      {'frontend_foreign':'gigaedge'}, {'ruaccent_size':'small'}):
            with self.assertRaises(settings.SettingsError):
                control.validate({'settings': value})

    def test_independent_profiles_round_trip(self):
        with tempfile.TemporaryDirectory() as d, patch.object(settings, 'CONFIG', Path(d)/'app.json'):
            settings.CONFIG.write_text('{"frontend_profile":"ruaccent"}')
            cfg = settings.load()
            self.assertEqual(cfg['frontend_profile'], 'ruaccent')
            self.assertEqual(cfg['gigaedge_frontend_profile'], 'gigaedge')
            for alisa in settings.FRONTEND_PROFILES:
                for giga in settings.FRONTEND_PROFILES:
                    with self.subTest(alisa=alisa, giga=giga):
                        # A partial API update or an older open settings page may
                        # submit only the Alisa profile. Keep the GigaEdge choice.
                        for k, v in [('gigaedge_frontend_profile', giga), ('frontend_profile', alisa)]:
                            control = SettingsControl(cfg, True, None)
                            settings.save(control.validate({'settings': {k: v}}))
                            cfg = settings.load()
                        self.assertEqual(cfg['frontend_profile'], alisa)
                        self.assertEqual(cfg['gigaedge_frontend_profile'], giga)

    def test_all_legacy_frontend_combinations(self):
        from itertools import product
        stages = ('pulsar', 'gigaedge')
        profiles = {('pulsar','pulsar','silero'): 'silero',
                    ('pulsar','pulsar','ruaccent'): 'ruaccent',
                    ('gigaedge','gigaedge','gigaedge'): 'gigaedge'}
        with tempfile.TemporaryDirectory() as d, patch.object(settings, 'CONFIG', Path(d)/'app.json'):
            for combo in product(stages, stages, ('silero','gigaedge','ruaccent')):
                keys = ('frontend_normalizer', 'frontend_foreign', 'frontend_accent')
                legacy = dict(zip(keys, combo), threads=2, frontend_threads=3, frontend_unload_with_tts=False)
                settings.CONFIG.write_text(json.dumps(legacy))
                with self.subTest(combo=combo):
                    cfg = settings.load()
                    self.assertEqual(cfg, settings.validate(legacy, legacy=True))
                    self.assertEqual(cfg['frontend_profile'], profiles.get(combo, 'gigaedge'))
                    self.assertEqual(cfg['gigaedge_frontend_profile'], 'gigaedge')
                    self.assertEqual(cfg['threads'], 2)
                    self.assertNotIn('frontend_threads', cfg)
                    self.assertNotIn('frontend_unload_with_tts', cfg)
                    self.assertEqual(settings.read(settings.CONFIG), legacy)
                    settings.save(cfg)
                    retired = set(keys) | {'frontend_unload_with_tts', 'frontend_threads'}
                    self.assertTrue(retired.isdisjoint(settings.read(settings.CONFIG)))
                    self.assertEqual(settings.load(), cfg)

    def test_profile_precedence_and_area_deletion(self):
        with tempfile.TemporaryDirectory() as d, patch.object(settings, 'CONFIG', Path(d)/'app.json'):
            with self.assertRaises(settings.SettingsError):
                settings.validate({'frontend_accent': []}, legacy=True)
            data = dict(frontend_accent='ruaccent', threads=8, frontend_threads=3, conversation_area_id='office')
            settings.CONFIG.write_text(json.dumps(data))
            cfg = settings.load()
            self.assertEqual(cfg['frontend_profile'], 'ruaccent')
            self.assertEqual(cfg['threads'], 4)
            settings.forget_area('office', cfg)
            saved = settings.read(settings.CONFIG)
            self.assertEqual(saved['conversation_area_id'], '')
            self.assertEqual(saved['threads'], 8)
            self.assertNotIn('frontend_threads', saved)
            self.assertNotIn('frontend_accent', saved)
            self.assertEqual(saved['frontend_profile'], 'ruaccent')
            settings.CONFIG.write_text(json.dumps(dict(data, frontend_profile='gigaedge')))
            self.assertEqual(settings.load()['frontend_profile'], 'gigaedge')

    def test_stage_assets(self):
        from frontend_contract import GIGA_FILES,VOICE_FILES,verify_giga_catalog,ALL_STAGES
        self.assertEqual(ALL_STAGES,'nfs')
        self.assertNotIn('r',GIGA_FILES)
        self.assertIn('homographs.tsv',GIGA_FILES['s'])
        self.assertIn('homographs.onnx',GIGA_FILES['s'])
        self.assertIn('homographs_variants.tsv',GIGA_FILES['s'])
        catalog={'tts/model/text/ru/'+name for names in GIGA_FILES.values() for name in names}
        self.assertNotIn('e_to_eh.tsv', GIGA_FILES['s'])
        catalog.update('tts/model/text/ru/' + name for name in VOICE_FILES)
        self.assertTrue(verify_giga_catalog(catalog))
        with self.assertRaises(ValueError):
            verify_giga_catalog(catalog-{'tts/model/text/ru/no_pause_words.txt'})
        with self.assertRaises(ValueError):
            verify_giga_catalog(catalog-{'tts/model/text/ru/homographs.tsv'})
        with self.assertRaises(ValueError):
            verify_giga_catalog(catalog|{'tts/model/text/ru/new-resource'})

    def test_stream(self):
        # This suite runs before the image is built. Exercise framing with
        # injected boundaries here, and actual Piper rules in the image.
        rules = SimpleNamespace(SENTENCE_BOUNDARY_RE=re.compile(r'[.!?](?=\s)'),
                                BREAK_RE=re.compile(r'\n\n'))
        with patch.dict('sys.modules', {'wyoming_piper.sentence_boundary': rules}):
            b = SentenceBuffer()
        self.assertEqual(b.feed('Температура 21.'), [])
        self.assertEqual(b.feed('5. Далее'), ['Температура 21.5.'])
        self.assertEqual(b.finish().strip(), 'Далее')
        self.assertEqual(b.finish(), '')

if __name__=='__main__': unittest.main()
