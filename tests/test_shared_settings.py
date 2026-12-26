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
    def test_migration_save_redaction(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with patch.object(settings,'CONFIG',root/'config.json'), patch.object(settings,'LEGACY',root/'options.json'), patch.object(settings,'LEGACY_REPLACEMENTS',root/'replace.json'):
                settings.LEGACY.write_text('{"stt_model":"v4_e2e_rnnt","mode":"native","threads":3,"ha_url":"http://ha:8123","ha_token":"private"}')
                settings.LEGACY_REPLACEMENTS.write_text('[{"heard":"роба рок","replace_with":"Roborock"}]')
                value=settings.load()
                self.assertEqual(value['stt_model'],settings.STT_MODELS[-1])
                self.assertEqual(value['threads'],3)
                self.assertEqual(len(value['stt_replacements']),1)
                control=SettingsControl(value,False,None,token_path=root/'admin')
                self.assertFalse(control.allowed({}))
                self.assertTrue(control.allowed({'authorization':'Bearer '+control.admin}))
                self.assertNotIn('ha_token',control.view()['settings'])
                with self.assertRaises(PermissionError):
                    control.apply({'settings':{'tts':False}}, {})
                with self.assertRaises(settings.SettingsError):
                    control.apply({'settings':{'threads':0}}, {'x-pulsar-csrf':control.csrf})
                self.assertTrue(control.apply({'settings':{'tts':False,'stt_replacements':[]}}, {'x-pulsar-csrf':control.csrf}))
                new=settings.load()
                self.assertFalse(new['tts'])
                self.assertEqual(new['ha_token'],'private')
                self.assertEqual(new['stt_replacements'],[])
                self.assertEqual(settings.CONFIG.stat().st_mode & 0o777, 0o600)
    def test_combinations(self):
        count=0
        for choices in configurations():
            native=FakeNative();pulsar=FakePulsar()
            cfg=dict(settings.DEFAULTS,**choices,frontend_pulsar_rules=False)
            p=Pipeline(cfg,pulsar=pulsar,native=native)
            self.assertIn('до́ма',p.prepare('д+ома'))
            for key,method,code in zip(KEYS,('normalize','foreign','yo','homographs','dictionary','unknown'),'NFYHDU'):
                if key=='frontend_foreign':continue # no foreign word in test
                if choices[key]=='pulsar':self.assertIn(method,pulsar.calls)
                else:self.assertIn(code,native.calls)
            count+=1
        self.assertEqual(count,64)
    def test_migrate_two_selectors(self):
        value=settings.validate({'frontend_stress':'gigaedge','frontend_normalizer':'pulsar'})
        self.assertEqual(value['frontend_dictionary'],'gigaedge')
        self.assertEqual(value['frontend_homographs'],'gigaedge')
        self.assertEqual(value['frontend_foreign'],'pulsar')
    def test_migrate_seven_selectors(self):
        value=settings.validate({'frontend_stress':'pulsar',
            'frontend_homograph_rules':'pulsar','frontend_homograph_model':'gigaedge'})
        self.assertEqual(value['frontend_homographs'],'gigaedge')
        self.assertNotIn('frontend_homograph_rules',value)
        self.assertNotIn('frontend_homograph_model',value)
        self.assertEqual(native_stages(value),'h')
        self.assertEqual(settings.validate(value),value)
        value=settings.validate({'frontend_homographs':'pulsar','frontend_homograph_model':'gigaedge'})
        self.assertEqual(value['frontend_homographs'],'pulsar')
        with self.assertRaises(settings.SettingsError):
            settings.validate({'frontend_homographs':'unknown'})
    def test_stage_assets(self):
        from frontend_contract import GIGA_FILES,verify_giga_catalog,ALL_STAGES
        self.assertEqual(ALL_STAGES,'nfyhdu')
        self.assertNotIn('r',GIGA_FILES)
        self.assertIn('homographs.tsv',GIGA_FILES['h'])
        self.assertIn('homographs.onnx',GIGA_FILES['h'])
        self.assertIn('homographs_variants.tsv',GIGA_FILES['h'])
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
