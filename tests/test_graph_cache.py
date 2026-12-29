"""Filesystem, runtime mismatch and CPU cache fallback tests without weights."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

import graph_cache as graphs


class GraphTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.root = self.temp / 'graphs'
        root = patch.object(graphs, 'ROOT', self.root)
        env = patch.dict(graphs.os.environ, PULSAR_GRAPH_CACHE='1')
        root.start()
        env.start()
        self.addCleanup(root.stop)
        self.addCleanup(env.stop)

    def test_digest_key_and_file_damage(self):
        def export(out):
            (out / 'a.onnx').write_bytes(b'graph')
        run = Mock(side_effect=export)
        def cache(key):
            return graphs.cached('tts', key, ['a.onnx'], run)
        dest, hit = cache('one')
        self.assertFalse(hit)
        self.assertTrue(cache('one')[1])
        self.assertFalse(cache('two')[1])
        (dest / 'a.onnx').write_bytes(b'garbage')
        self.assertFalse(cache('two')[1])
        (dest / 'index.json').write_text('[]')
        self.assertFalse(cache('two')[1])
        self.assertEqual(run.call_count, 4)

    def test_interrupted_export_preserves_original(self):
        def export(out):
            (out / 'a.onnx').write_bytes(b'graph')
        def interrupted(out):
            export(out)
            raise OSError('disk full')
        dest, _ = graphs.cached('tts', 'old', ['a.onnx'], export)
        with self.assertRaises(OSError):
            graphs.cached('tts', 'new', ['a.onnx'], interrupted)
        self.assertTrue(graphs.valid(dest,'old',['a.onnx']))
        self.assertFalse(graphs.valid(dest,'new',['a.onnx']))

    def test_untrusted_root_and_symlink(self):
        outside = self.temp / 'other'
        outside.mkdir()
        self.root.symlink_to(outside)
        with self.assertRaises(PermissionError):
            graphs.cached('tts','bad',['x'],Mock())
        self.root.unlink()
        self.root.mkdir()
        (self.root / 'tts').symlink_to(outside)
        with self.assertRaises(ValueError):
            graphs.cached('tts','bad',['x'],Mock())
        self.assertFalse(list(outside.iterdir()))

    def test_pinned_yaml_and_unknown_layout(self):
        sample = '  tts_interpreter_params:\n    models_path: models\n'
        optimized = graphs.optimized_config(sample)
        self.assertIn('    optimization_level: disable\n    models_path: models', optimized)
        self.assertEqual(graphs.optimized_config(optimized.replace('disable','basic')), optimized)
        with self.assertRaises(ValueError):
            graphs.optimized_config('unsupported: true\n')

    def test_sdk_view_retains_original_text_and_external_data(self):
        source = self.temp / 'model'
        (source / 'models').mkdir(parents=True)
        (source / 'text').mkdir()
        (source / 'config.yaml').write_text('  tts_interpreter_params:\n    models_path: models\n')
        data = source / 'models/decoder.onnx.data'
        data.write_bytes(b'weights')
        for i in range(7):
            (source / 'models' / f'{i}.onnx').write_bytes(b'original')
        def export(args, **kw):
            for i in range(7):
                (Path(args[3]) / f'{i}.onnx').write_bytes(b'cached')
        with patch.object(graphs, 'NATIVE', data), patch('importlib.metadata.version', return_value='1'), \
                patch('subprocess.run', side_effect=export) as call:
            for _ in range(2):
                with graphs.edge_view(source,2) as root:
                    self.assertNotEqual(root,source)
                    self.assertEqual((root/'text').resolve(), source/'text')
                    self.assertEqual((root/'models/decoder.onnx.data').resolve(), data)
                    self.assertEqual((root/'models/1.onnx').read_bytes(), b'cached')
            call.assert_called_once()
            call.side_effect = OSError('disk full')
            with graphs.edge_view(source,4) as root:
                self.assertEqual(root,source)

    def test_alisa_cpu_options_and_stock_fallback(self):
        source = self.temp / 'test.onnx'
        source.write_bytes(b'voice')
        cfg = self.temp / 'config.json'
        cfg.write_text(json.dumps({'name':'test'}))
        original = Mock(return_value='stock')
        options = []
        def session(path, so, providers):
            self.assertEqual(providers, ['CPUExecutionProvider'])
            if hasattr(so,'optimized_model_filepath'):
                Path(so.optimized_model_filepath).write_bytes(b'optimized')
            options.append(so)
            return True
        ort = SimpleNamespace(__version__='1', SessionOptions=SimpleNamespace, InferenceSession=session,
                              GraphOptimizationLevel=SimpleNamespace(ORT_DISABLE_ALL=0))
        config = SimpleNamespace(PiperConfig=SimpleNamespace(from_dict=lambda x: x))
        with patch.dict('sys.modules', {'onnxruntime':ort,'piper_tts.config':config}):
            for _ in range(2):
                v = graphs.alisa_voice(SimpleNamespace, original, source, cfg, espeak_data_dir='/old')
                self.assertEqual(v.espeak_data_dir,Path('/old'))
            self.assertEqual(options[1].graph_optimization_level,0)
            original.assert_not_called()
            ort.InferenceSession = Mock(side_effect=ValueError())
            self.assertEqual(graphs.alisa_voice(SimpleNamespace,original,source,cfg), 'stock')
            original.assert_called_once()


if __name__ == '__main__':
    unittest.main()
