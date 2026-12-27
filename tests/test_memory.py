import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import memory
import monitor


class MemoryTests(unittest.TestCase):
    def test_cgroup(self):
        for v2 in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base = root if v2 else root / 'memory'
                base.mkdir(exist_ok=True)
                def put(name, value):
                    (base/name).write_text(value)
                put('memory.current' if v2 else 'memory.usage_in_bytes', '1000')
                put('memory.max' if v2 else 'memory.limit_in_bytes', 'max' if v2 else str(1<<62))
                put('memory.stat', 'anon 400\nfile 500\ninactive_file 300\nkernel 100\n' if v2 else
                    'total_rss 400\ntotal_cache 500\ntotal_inactive_file 300\n')
                actual = memory.container(root)
                self.assertEqual(actual['working_set_bytes'], 700)
                self.assertEqual(actual['anonymous_bytes'], 400)
                self.assertEqual(actual['file_bytes'], 500)
                self.assertEqual(actual['limit_state'], 'unlimited')
                self.assertIsNone(actual['limit_bytes'])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(memory.container(Path(tmp))['limit_state'], 'unavailable')

    def test_native_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for pid, parent, pss in [(10, 1, 21), (11, 10, 120), (12, 11, 10), (13, 1, 100)]:
                folder = root/str(pid)
                folder.mkdir()
                (folder/'stat').write_text(f'{pid} (sdk) S {parent}')
                (folder/'smaps_rollup').write_text(f'Rss: {pss*2} kB\nPss: {pss} kB\nPss_Anon: {pss-5} kB\nPss_File: 5 kB\nPss_Shmem: 0 kB\nPrivate_Dirty: {pss-5} kB\n')
            actual = memory.tree(10, proc_root=root)
            self.assertEqual(actual['pss_bytes'], 151*1024)
            self.assertEqual(actual['process_count'], 3)
            self.assertEqual(actual['pss_anon_bytes'], 136*1024)
            self.assertEqual(actual['pss_file_bytes'], 15*1024)
            self.assertEqual(actual['pss_shmem_bytes'], 0)
            self.assertEqual(actual['private_dirty_bytes'], 136*1024)
            # Older kernels may expose only aggregate PSS, while /status
            # supplies RSS when smaps_rollup is unavailable.
            (root/'11'/'smaps_rollup').unlink()
            (root/'11'/'status').write_text('VmRSS: 240 kB\n')
            actual = memory.tree(10, proc_root=root)
            self.assertEqual(actual['rss_bytes'], 302*1024)
            self.assertIsNone(actual['pss_bytes'])
            self.assertIsNone(actual['pss_file_bytes'])
            self.assertEqual(memory.tree(None)['pss_file_bytes'], 0)

    def test_engine_totals_no_double_count(self):
        tts = Mock()
        tts.status.return_value = dict(name='tts', models=[
            dict(name='tts', model_family='Alisa', pid=1),
            dict(name='tts', model_family='GigaEdge', pid=2)])
        with patch.object(memory,'tree',side_effect=[
            dict(pss_bytes=10, rss_bytes=15, process_count=1),
            dict(pss_bytes=20, rss_bytes=25, process_count=2)]), patch.object(monitor,'weights_bytes',return_value=None):
            data = monitor.snapshot({'tts':tts})
        self.assertEqual(data['engines'], {'pss_bytes':30,'rss_bytes':40})
        self.assertEqual(data['model_engines'], {'pss_bytes':30,'rss_bytes':40})
        self.assertNotIn('auxiliary', data)
        frontend=Mock()
        frontend.status.return_value=dict(name='frontend',pid=3,state='idle',idle_seconds=0)
        with patch.object(memory,'tree',side_effect=[
            dict(pss_bytes=10,rss_bytes=15,process_count=1),
            dict(pss_bytes=20,rss_bytes=25,process_count=2),
            dict(pss_bytes=40,rss_bytes=50,process_count=2)]), patch.object(monitor,'weights_bytes',return_value=None):
            data=monitor.snapshot({'tts':tts,'frontend':frontend})
        self.assertEqual(data['engines'], {'pss_bytes':70,'rss_bytes':90})
        self.assertEqual(data['model_engines'], {'pss_bytes':30,'rss_bytes':40})
        self.assertEqual(next(c for c in data['components'] if c['name']=='frontend')['pss_bytes'],40)
        with patch.object(memory,'tree',side_effect=[
            dict(pss_bytes=None,rss_bytes=15,process_count=1),
            dict(pss_bytes=20,rss_bytes=25,process_count=2),
            dict(pss_bytes=40,rss_bytes=50,process_count=2)]), patch.object(monitor,'weights_bytes',return_value=None):
            data = monitor.snapshot({'tts':tts,'frontend':frontend})
        self.assertEqual(data['model_engines'], {'pss_bytes':None,'rss_bytes':40})
        self.assertEqual(next(c for c in data['components'] if c['name']=='frontend')['pss_bytes'],40)



if __name__ == '__main__':
    unittest.main()
