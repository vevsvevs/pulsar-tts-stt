import asyncio
import threading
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
            self.assertIsNone(memory.tree(15, proc_root=root)['pss_bytes'])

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
        frontend.status.return_value=dict(name='frontend',pid=3,state='idle',idle_seconds=0,
                                          profile='silero',families=['Alisa'])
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
        display = data['components'][0]['models'][0]['display']
        self.assertIsNone(display['pss_bytes'])
        self.assertEqual(display['rss_bytes'], 65)
        self.assertEqual(next(c for c in data['components'] if c['name']=='frontend')['pss_bytes'],40)



class SamplerTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_scan_for_many_viewers_fresh_states_and_pid_switch(self):
        main = threading.get_ident()
        worker = Mock(args=())
        worker.status.return_value = dict(name='stt', pid=7, state='idle', unload_in=5)
        worker.status.side_effect = lambda: (self.assertEqual(threading.get_ident(), main)
                                              or worker.status.return_value)
        sampler = monitor.StatusSampler({'stt': worker})

        def measure(pid, index):
            self.assertNotEqual(threading.get_ident(), main)
            return dict(rss_bytes=pid*10, pss_bytes=pid*5, process_count=1)

        with patch.object(memory, 'tree', side_effect=measure) as tree, \
                patch.object(memory, 'process_index', return_value={}) as scan:
            scan.assert_not_called()
            rows = await asyncio.gather(*(sampler.get() for _ in range(12)))
            self.assertTrue(all(r['components'][1]['rss_bytes'] == 70 for r in rows))
            worker.status.return_value.update(state='active', unload_in=None)
            updated = (await sampler.get())['components'][1]
            self.assertEqual(updated['state'], 'active')
            self.assertIsNone(updated['unload_in'])
            self.assertEqual(rows[0]['components'][1]['unload_in'], 5)
            scan.assert_called_once()
            tree.assert_called_once()
            worker.status.return_value['pid'] = 8
            self.assertEqual((await sampler.get())['components'][1]['rss_bytes'], 80)
            self.assertEqual(scan.call_count, 2)
            sampler.until = 0
            await sampler.get()
            self.assertEqual(scan.call_count, 3)

    async def test_retained_pid_does_not_cache_previous_weights(self):
        row = dict(name='stt', pid=7, state='idle')
        worker = Mock(args=())
        worker.status.return_value = row
        sampler = monitor.StatusSampler({'stt': worker})
        with patch.object(memory,'tree', side_effect=[
                dict(pss_bytes=size, rss_bytes=size, process_count=1) for size in (300, 70, 301)]):
            for state, expected in [('idle',300),('unloaded',70),('active',301)]:
                row['state'] = state
                data = await sampler.get()
                self.assertEqual(data['engines']['pss_bytes'],expected)
                self.assertEqual(data['components'][1]['pss_bytes'],expected)

    async def test_one_client_aborts_while_pid_changes_during_io(self):
        worker = Mock(args=())
        worker.status.return_value = dict(name='stt', pid=7, state='idle')
        sampler = monitor.StatusSampler({'stt':worker})
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), threading.Event()

        def sample(pid, index):
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(release.wait(2))
            return dict(rss_bytes=pid*10, pss_bytes=pid*5, process_count=1)

        with patch.object(memory, 'tree', side_effect=sample) as tree:
            first = asyncio.create_task(sampler.get())
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(sampler.get())
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            worker.status.return_value['pid'] = 9
            release.set()
            result = await asyncio.wait_for(second, 2)
            self.assertEqual(result['components'][1]['rss_bytes'], 90)
            self.assertEqual(tree.call_count, 2)

    async def test_weight_cache_rescans_on_replacement_or_profile_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = root / 'selected'
            model.mkdir()
            (model / 'speech.onnx').write_bytes(b'1234')
            (model / 'vocab.txt').write_bytes(b'ignored')
            stt = Mock(args=('GigaAM', str(model)))
            stt.status.return_value = dict(name='stt', pid=None, state='unloaded')
            sampler = monitor.StatusSampler({'stt':stt})

            async def size():
                return (await sampler.get())['components'][1]['weights_bytes']

            with patch.object(monitor, 'weights_bytes', wraps=monitor.weights_bytes) as scan:
                self.assertEqual(await size(), 4)
                sampler.until = 0
                self.assertEqual(await size(), 4)
                scan.assert_called_once()
                model.rename(root / 'previous')
                model.mkdir()
                (model / 'speech.onnx').write_bytes(b'123456')
                sampler.until = 0
                self.assertEqual(await size(), 6)
                self.assertEqual(scan.call_count, 2)
                stt.args = ('GigaAM', str(root / 'previous'))
                self.assertEqual(await size(), 4)
                self.assertEqual(scan.call_count, 3)

    async def test_bundled_conversation_and_scene_sizes_remain_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'model').mkdir()
            (root / 'model' / 'voice.gguf').write_bytes(b'1234')
            (root / 'model' / 'notes.txt').write_bytes(b'ignored')
            conversation = Mock(args=(str(root),))
            conversation.status.return_value = dict(name='conversation', pid=None,
                                                    state='unloaded', scene_bytes=20)
            data = await monitor.StatusSampler({'conversation':conversation}).get()
            self.assertEqual(data['components'][2]['weights_bytes'], 4)
            self.assertEqual(data['components'][2]['scene_bytes'], 20)


if __name__ == '__main__':
    unittest.main()
