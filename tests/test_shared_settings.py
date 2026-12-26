"""Pure checks before model builds, with no external network."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import settings
from frontend_pipeline import Pipeline, SentenceBuffer
from web_settings import SettingsControl

class FakeNative:
    def __init__(self): self.calls=[]
    def transform(self,text,stage):
        self.calls.append(stage)
        return text if stage=='N' else 'дома+'
    def close(self): pass

class FakeNormalizer:
    def normalize(self,text): return text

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
        for norm in settings.PROVIDERS:
            for stress in settings.PROVIDERS:
                native=FakeNative()
                p=Pipeline(dict(settings.DEFAULTS,frontend_normalizer=norm,frontend_stress=stress,frontend_pulsar_rules=False),
                           normalizer=FakeNormalizer(),accentor=lambda t:'д+ома',native=native)
                self.assertIn('д',p.prepare('дома'))
                self.assertEqual(native.calls, (['N'] if norm=='gigaedge' else [])+(['S'] if stress=='gigaedge' else []))
    def test_stream(self):
        b=SentenceBuffer()
        self.assertEqual(b.feed('Температура 21.5. '),['Температура 21.5.'])
        self.assertEqual(b.feed('Дома'),[])
        self.assertEqual(b.finish(),'Дома')

if __name__=='__main__': unittest.main()
