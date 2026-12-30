"""CPU policy, fresh installation and migration, without downloading models."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cpu_limits
import gigaam
import settings
from web_settings import SettingsControl


class Limits(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.membership = self.root / 'membership'
        self.total = self.enterContext(patch('cpu_limits.os.cpu_count', return_value=8))
        self.allowed = self.enterContext(patch('cpu_limits.os.sched_getaffinity', return_value={0, 2, 4, 6}))

    def limit(self):
        return cpu_limits.thread_limit(self.root, self.membership)

    def test_affinity_fallback_and_engine_cap(self):
        self.assertEqual(self.limit(), 4)
        self.total.return_value = 2
        self.assertEqual(self.limit(), 2)
        self.allowed.side_effect = OSError()
        self.total.return_value = 64
        self.assertEqual(self.limit(), 16)
        self.total.return_value = None
        self.assertEqual(self.limit(), 1)

    def test_v2_container_quota(self):
        self.membership.write_text('0::/\n')
        for data, n in [('50000 100000', 1), ('150000 100000', 1), ('200000 100000', 2),
                        ('900000 100000', 4), ('max 100000', 4), ('', 4), ('100 0', 4), ('bad', 4)]:
            (self.root / 'cpu.max').write_text(data)
            self.assertEqual(self.limit(), n)

    def test_nested_v2_and_outside_namespace(self):
        child = self.root / 'services' / 'container'
        child.mkdir(parents=True)
        self.membership.write_text('0::/services/container')
        (child / 'cpu.max').write_text('max 100000')
        (child.parent / 'cpu.max').write_text('200000 100000')
        self.assertEqual(self.limit(), 2)
        (child / 'cpu.max').write_text('50000 100000')
        self.assertEqual(self.limit(), 1)
        self.membership.write_text('0::/../services/container')
        self.assertEqual(self.limit(), 4)

    def test_v1_combined_controller(self):
        child = self.root / 'cpu,cpuacct' / 'parent' / 'app'
        child.mkdir(parents=True)
        self.membership.write_text('7:memory:/somewhere\n3:cpu,cpuacct:/parent/app\n')
        for folder, quota in ((child, '-1'), (child.parent, '250000')):
            (folder / 'cpu.cfs_quota_us').write_text(quota)
            (folder / 'cpu.cfs_period_us').write_text('100000')
        self.assertEqual(self.limit(), 2)
        (child / 'cpu.cfs_quota_us').write_text('50000')
        self.assertEqual(self.limit(), 1)


class Profiles(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('CONFIG', 'LEGACY', 'LEGACY_REPLACEMENTS'):
            self.enterContext(patch.object(settings, name, root / name))
        self.limit = self.enterContext(patch.object(settings, 'thread_limit', return_value=4))

    def test_new_and_existing_choices(self):
        cfg = settings.load()
        self.assertEqual(set(settings.THREAD_FIELDS), {'threads', 'stt_threads', 'conversation_threads'})
        self.assertNotIn('frontend_threads', cfg)
        self.assertFalse(cfg['stt'])
        self.assertEqual(cfg['stt_model'], 'GigaAM v4 RNN-T')
        self.assertEqual(gigaam.MODELS[cfg['stt_model']], 'v4_rnnt')
        self.assertNotIn('e2e', gigaam.V4_PARTS['v4_rnnt'][0])
        for alias, label in gigaam.ALIASES.items():
            settings.LEGACY.write_text(json.dumps({'stt_model': alias, 'stt': True}))
            self.assertEqual(settings.load()['stt_model'], label)
        for label in gigaam.MODELS:
            settings.save(dict(cfg, stt_model=label))
            self.assertEqual(settings.load()['stt_model'], label)

    def test_reduced_cpu_without_overwriting_saved_profile(self):
        settings.CONFIG.write_text('{"frontend_threads":4}')
        self.assertEqual(settings.load()['threads'], settings.DEFAULTS['threads'])
        settings.save(dict.fromkeys(settings.THREAD_FIELDS, 4))
        saved = settings.CONFIG.read_bytes()
        self.limit.return_value = 1
        cfg = settings.load()
        view = SettingsControl(cfg, True, None).view()
        self.assertEqual(view['choices']['threads'], [1])
        for field in settings.THREAD_FIELDS:
            self.assertEqual(cfg[field], 1)
            self.assertEqual(view['settings'][field], 1)
        self.assertEqual(saved, settings.CONFIG.read_bytes())
        self.limit.return_value = 4
        self.assertEqual(settings.load()['threads'], 4)

    async def test_stale_confirmation_never_installs_or_switches(self):
        control = SettingsControl(settings.load(), True, None)
        value = control.validate({'settings': {'threads': 4}})
        self.limit.return_value = 1
        with self.assertRaises(settings.SettingsError):
            await control.commit(value, [object()])

    def test_check_changed_limits(self):
        control = SettingsControl(settings.load(), True, None)
        self.assertEqual(control.view()['choices']['threads'], [1, 2, 3, 4])
        self.limit.return_value = 1
        for field in settings.THREAD_FIELDS:
            for n in (False, 0, '1', 2, 16, 17):
                with self.assertRaises(settings.SettingsError):
                    control.validate({'settings': {field: n}})
        result = control.validate({'settings': {'stt': True}})
        self.assertTrue(all(result[k] == 1 for k in settings.THREAD_FIELDS))


if __name__ == '__main__':
    unittest.main()
