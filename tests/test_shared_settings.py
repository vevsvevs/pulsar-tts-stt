"""Pure checks before model builds, with no external network."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import settings
from frontend_pipeline import Pipeline, SentenceBuffer
from web_settings import SettingsControl

from frontend_contract import KEYS,configurations,native_stages
class FakeNative:
    def __init__(self):self.calls=[]
    def transform(self,text,stage):
        self.calls.append(stage)
        return text.split('\x00')[0]
    def close(self):pass

class FakePulsar:
    def __init__(self):self.calls=[]
    def start_request(self):pass
    def __getattr__(self,key):
        def stage(text):
            self.calls.append(key);return text
        return stage

class TestSettings(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(settings, 'thread_limit', return_value=4))

    def test_frontend_lifecycle_defaults_validation_and_migration(self):
        for cfg in ({}, {'threads': 5}, {'frontend_accent':'gigaedge'}):
            value = settings.validate(cfg, legacy=True)
            self.assertEqual(value['frontend_threads'], 1)
            self.assertIs(value['frontend_unload_with_tts'], True)
        value = settings.validate({'frontend_threads': 4, 'frontend_unload_with_tts': False})
        self.assertEqual(value['frontend_threads'], 4)
        self.assertIs(value['frontend_unload_with_tts'], False)
        for patch_value in ({'frontend_threads':0}, {'frontend_threads':17},
                            {'frontend_threads':True}, {'frontend_unload_with_tts':1}):
            with self.assertRaises(settings.SettingsError):
                settings.validate(patch_value)

    def test_empty_ha_schema_imports_persisted_options_before_reset(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with patch.object(settings,'CONFIG',root/'config.json'), patch.object(settings,'LEGACY',root/'options.json'), patch.object(settings,'LEGACY_REPLACEMENTS',root/'replace.json'), patch('settings.http.client.HTTPConnection') as conn:
                # Supervisor's empty schema removes every old field from
                # options.json, but self/info still contains the user values.
                settings.LEGACY.write_text('{}')
                response = conn.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = b'{"data":{"options":{"threads":4,"stt":true,"stt_idle":9}}}'
                cfg = settings.load(supervisor_token='test-supervisor')
                conn.return_value.request.assert_called_once_with('GET','/addons/self/info',headers={'Authorization':'Bearer test-supervisor'})
                self.assertEqual((cfg['threads'], cfg['stt'], cfg['stt_idle']), (4, True, 9))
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

    def test_combinations(self):
        from unittest.mock import Mock
        profiles=list(configurations())
        self.assertEqual(len(profiles),12)
        for cfg in profiles:
            native, pulsar = FakeNative(), FakePulsar()
            small = Mock()
            small.process_all.side_effect = lambda text: text.lower()
            pipe=Pipeline(settings.validate(cfg),pulsar=pulsar,native=native,ruaccent=small)
            self.assertEqual(pipe.prepare('Д+ома, замо́к!'), 'До́ма, замо́к!')
            self.assertEqual('normalize' in pulsar.calls, cfg['frontend_normalizer']=='pulsar')
            self.assertEqual('N' in native.calls, cfg['frontend_normalizer']=='gigaedge')
            self.assertEqual('S' in native.calls, cfg['frontend_accent']=='gigaedge')
            self.assertEqual(small.process_all.call_count, int(cfg['frontend_accent']=='ruaccent'))
            for step in ('yo','homographs','dictionary','unknown','neural_yo'):
                self.assertEqual(pulsar.calls.count(step),int(cfg['frontend_accent']=='silero'))
            self.assertEqual('s' in native_stages(cfg), cfg['frontend_accent']=='gigaedge')

    def test_reject_retired_fields_and_unavailable_models(self):
        for value in ({'frontend_stress':'gigaedge'}, {'frontend_accent':'pulsar'},
                      {'frontend_accent':'medium'}, {'frontend_normalizer':'ruaccent'},
                      {'frontend_foreign':'silero'}, {'ruaccent_size':'small'}):
            with self.assertRaises(settings.SettingsError):
                settings.validate(value)
        self.assertEqual(settings.validate({})['frontend_accent'],'silero')

    def test_marks_and_context(self):
        from frontend_pipeline import merge_marks
        from stress_fix_ru import fix
        self.assertEqual(merge_marks('Д+ома, елка! Ёж', 'дом+а ёлка еж'), 'Д+ома, ёлка! Ёж')
        self.assertEqual(fix('Жители села', 'Жители сел+а'), 'Жители сел+а')
        self.assertEqual(fix('Батарейка села', 'Батарейка сел+а'), 'Батарейка с+ела')
        with self.assertRaises(ValueError):
            merge_marks('Дом', 'кот')

    def test_stage_assets(self):
        from frontend_contract import GIGA_FILES,verify_giga_catalog,ALL_STAGES
        self.assertEqual(ALL_STAGES,'nfs')
        self.assertNotIn('r',GIGA_FILES)
        self.assertIn('homographs.tsv',GIGA_FILES['s'])
        self.assertIn('homographs.onnx',GIGA_FILES['s'])
        self.assertIn('homographs_variants.tsv',GIGA_FILES['s'])
        catalog={'tts/model/text/ru/'+name for names in GIGA_FILES.values() for name in names}
        self.assertTrue(verify_giga_catalog(catalog))
        with self.assertRaises(ValueError):
            verify_giga_catalog(catalog-{'tts/model/text/ru/homographs.tsv'})
        with self.assertRaises(ValueError):
            verify_giga_catalog(catalog|{'tts/model/text/ru/new-resource'})
    def test_stream(self):
        b=SentenceBuffer()
        self.assertEqual(b.feed('Температура 21.5. '),['Температура 21.5.'])
        self.assertEqual(b.feed('Дома'),[])
        self.assertEqual(b.finish(),'Дома')

if __name__=='__main__': unittest.main()
