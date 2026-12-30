"""A cache survives worker reloads, never a new application session."""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import graph_cache
import model_store
from scene_store import Scenes


class SessionCacheTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.home / 'data'
        self.data.mkdir()
        self.graphs = self.data / 'graph-cache'
        self.scenes = self.data / 'gigaedge' / 'scenes'
        self.enterContext(patch.object(graph_cache, 'ROOT', self.graphs))
        self.enterContext(patch.object(model_store.edge, 'CACHE', self.scenes.parent))
        self.enterContext(patch.object(model_store.gigaam, 'CACHE', self.data / 'gigaam'))
        self.enterContext(patch.object(model_store, 'DATA', self.data))
        self.enterContext(patch.dict(os.environ, PULSAR_CACHE_SESSION='previous'))
        self.key = ('room', 'female')

    def index(self):
        scenes = Scenes(self.scenes, 'local', 'formal')
        scenes.engine = 'test'
        scenes.sizes = scenes._scan('layout', [self.key])
        return scenes

    def snapshot(self):
        scenes = self.index()
        with tempfile.TemporaryFile() as scratch:
            scratch.write(b'x' * 128)
            scratch.flush()
            scenes._publish(self.key, scratch)
        return scenes.path(self.key)

    @staticmethod
    def load():
        return graph_cache.cached('alisa', graph_cache.fingerprint('voice'), ['alisa.onnx'],
                                  lambda out: (out / 'alisa.onnx').write_bytes(b'graph'))

    def test_reload_and_restart(self):
        model_store.start_cache_session()
        session = os.environ['PULSAR_CACHE_SESSION']
        self.assertNotEqual(session, 'previous')
        folder, hit = self.load()
        self.assertFalse(hit)
        snapshot = self.snapshot()
        # A settings reload or a fresh worker must reuse the same files.
        model_store.cleanup(dict(keep_models=True), startup=True)
        self.assertTrue(self.load()[1])
        self.assertEqual(self.index().sizes, {self.key: 128})
        child = subprocess.check_output(
            [sys.executable, '-c', "import graph_cache; print(graph_cache.fingerprint('voice'))"],
            text=True)
        self.assertEqual(child.strip(), graph_cache.fingerprint('voice'))
        model_store.start_cache_session()
        self.assertNotEqual(session, os.environ['PULSAR_CACHE_SESSION'])
        self.assertFalse(snapshot.exists())
        self.assertFalse(folder.exists())
        self.assertFalse(self.load()[1])
        self.assertFalse(self.index().sizes)

    def test_failed_cleanup_cannot_revalidate_old_graph_or_snapshot(self):
        folder, _ = self.load()
        snapshot = self.snapshot()
        log = io.StringIO()
        with patch.object(Path, 'unlink', side_effect=PermissionError), redirect_stdout(log):
            model_store.start_cache_session()
        self.assertIn('ONNX', log.getvalue())
        self.assertIn('KV', log.getvalue())
        self.assertTrue((folder / 'index.json').exists())
        self.assertTrue(snapshot.exists())
        self.assertFalse(self.load()[1])
        self.assertFalse(self.index().sizes)
        self.assertNotEqual(self.snapshot(), snapshot)

    def test_only_generated_artifacts_removed(self):
        keep = ['pulsar-settings.json', 'options.json', 'web-admin.token',
                'gigaam/v4_rnnt/encoder.onnx', 'gigaedge/function_calling/model/function_calling.gguf',
                'gigaedge/scenes/notes.kv', 'gigaedge/scenes/.unrelated.tmp', 'graph-cache/custom.lock',
                'graph-cache/custom/decoder.onnx', 'graph-cache/alisa/notes.txt',
                'graph-cache/.alisa-manual/new/alisa.onnx', 'graph-cache/gigaedge/other.onnx']
        remove = ['gigaedge/scenes/' + 'a' * 64 + '.kv', 'gigaedge/scenes/.scene-abc_1.tmp',
                  'graph-cache/alisa/alisa.onnx', 'graph-cache/alisa/index.json', 'graph-cache/alisa.lock',
                  'graph-cache/gigaedge/decoder.onnx', 'graph-cache/gigaedge/index.json',
                  'graph-cache/gigaedge.lock', 'graph-cache/.alisa-tmp1234/new/alisa.onnx',
                  'graph-cache/.gigaedge-4321abcd/old/bert.onnx']
        for name in keep + remove:
            file = self.data / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('data')
        model_store.start_cache_session()
        for name in keep:
            self.assertEqual((self.data / name).read_text(), 'data', name)
        for name in remove:
            self.assertFalse((self.data / name).exists(), name)
        self.assertFalse((self.graphs / '.alisa-tmp1234').exists())
        self.assertFalse((self.graphs / '.gigaedge-4321abcd').exists())
        with self.assertRaises(ValueError):
            self.load()
        self.assertTrue((self.graphs / 'alisa/notes.txt').exists())

    def test_links_do_not_reach_external_data(self):
        outside = self.home / 'outside'
        outside.mkdir()
        graph = outside / 'alisa.onnx'
        scene = outside / ('b' * 64 + '.kv')
        graph.write_bytes(b'private')
        scene.write_bytes(b'private')
        self.graphs.mkdir()
        self.scenes.parent.mkdir()
        (self.graphs / 'alisa').symlink_to(outside)
        (self.graphs / 'alisa.lock').symlink_to(graph)
        self.scenes.symlink_to(outside)
        model_store.start_cache_session()
        self.assertTrue((self.graphs / 'alisa').is_symlink())
        self.assertTrue((self.graphs / 'alisa.lock').is_symlink())
        self.assertTrue(self.scenes.is_symlink())
        self.assertEqual(graph.read_bytes(), b'private')
        self.assertEqual(scene.read_bytes(), b'private')

    def test_symlinked_parents_and_roots(self):
        folder, _ = self.load()
        snapshot = self.snapshot()
        for root in (self.graphs, self.scenes.parent, self.data):
            original = self.home / 'elsewhere'
            root.rename(original)
            root.symlink_to(original)
            model_store.start_cache_session()
            self.assertTrue(root.is_symlink())
            root.unlink()
            original.rename(root)
            if root == self.graphs:
                self.assertTrue((folder / 'index.json').exists())
                snapshot = self.snapshot()
            elif root == self.scenes.parent:
                self.assertTrue(snapshot.exists())
                folder, _ = self.load()
            else:
                self.assertTrue(snapshot.exists())
                self.assertTrue((folder / 'index.json').exists())


if __name__ == '__main__':
    unittest.main()
