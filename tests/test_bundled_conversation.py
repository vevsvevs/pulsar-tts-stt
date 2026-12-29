"""Offline agent, pinned image assets, and upgrade of previously writable weights."""
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gigaedge_models as edge
import model_store as store
import bake_conversation


class BundledConversation(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(work)
        for obj, attr, path in (
            (store, "DATA", "data"),
            (edge, "CACHE", "data/gigaedge"),
            (edge, "CONVERSATION", "image/opt/gigaedge/function_calling"),
            (store.gigaam, "CACHE", "data/gigaam"),
            (store.graph_cache, "ROOT", "data/graphs"),
            (store.ru, "CACHE", "data/ruaccent"),
        ):
            self.enterContext(patch.object(obj, attr, root / path))
        repo, revision, files = edge.spec("function_calling")
        self.base = f"https://huggingface.co/{repo}/resolve/{revision}/function_calling/"
        self.content = {name: name.encode() for name in files}
        self.files = {name: dict(sha256=hashlib.sha256(blob).hexdigest(), size=len(blob))
                      for name, blob in self.content.items()}
        self.enterContext(patch.object(edge, "spec", return_value=(repo, revision, self.files)))
        self.network = self.enterContext(patch("urllib.request.urlopen", side_effect=self.receive))
        self.enterContext(patch("gigaedge_models.time.sleep"))

    def receive(self, url, timeout):
        self.assertTrue(url.startswith(self.base))
        response = io.BytesIO(self.content[url.removeprefix(self.base)])
        response.url = url
        return response

    def test_pinned_build_then_offline(self):
        bake_conversation.bake(edge.CONVERSATION)
        self.assertTrue(edge.check(edge.CONVERSATION, self.files))
        self.assertEqual(self.network.call_count, 3)
        self.network.reset_mock()
        self.network.side_effect = OSError("offline")
        active = dict(stt=False, conversation=True, tts=True)
        self.assertEqual(store.plan(active, dict(active, conversation=False)), ([], [], {}))
        self.assertEqual(edge.prepare("function_calling", edge.CACHE), edge.CONVERSATION)
        self.assertFalse(store.DATA.exists())
        self.network.assert_not_called()

    def test_reject_incomplete_manifest_and_wrong_hash(self):
        with patch.dict(self.files):
            del self.files["meta.json"]
            with self.assertRaisesRegex(ValueError, "manifest"):
                bake_conversation.bake(edge.CONVERSATION)
        self.network.assert_not_called()
        self.content["model/function_calling.gguf"] = b"x" * len(self.content["model/function_calling.gguf"])
        with self.assertRaisesRegex(ValueError, "SHA256"):
            bake_conversation.bake(edge.CONVERSATION)
        self.assertFalse((edge.CONVERSATION / "model/function_calling.gguf").exists())
        self.assertFalse(list(edge.CONVERSATION.rglob("*.part")))

    def test_migration_leaves_unrelated_files_and_symlinks(self):
        previous = edge.CACHE / "function_calling"
        bake_conversation.bake(previous)
        bake_conversation.bake(edge.CONVERSATION)
        backup = previous / "model/backup.txt"
        backup.write_text("untouched")
        (previous / "outside").symlink_to(edge.CONVERSATION)
        store.migrate_bundled()
        self.assertEqual(backup.read_text(), "untouched")
        self.assertTrue((previous / "outside").is_symlink())
        self.assertTrue(edge.check(edge.CONVERSATION, self.files))
        self.assertFalse((previous / "model/function_calling.gguf").exists())

    def test_migration_and_stt_cleanup_preserve_generated_caches(self):
        previous = edge.CACHE / "function_calling"
        bake_conversation.bake(previous)
        snapshot = edge.CACHE / "scenes" / ("a" * 64 + ".kv")
        snapshot.parent.mkdir()
        snapshot.write_bytes(b"snapshot")
        graphs = [store.graph_cache.ROOT / voice / "weights.onnx" for voice in ("alisa", "gigaedge")]
        for graph in graphs:
            graph.parent.mkdir(parents=True)
            graph.write_bytes(b"optimized")
        store.migrate_bundled()
        self.assertTrue(edge.check(previous, self.files))
        bake_conversation.bake(edge.CONVERSATION)
        self.network.reset_mock()
        store.migrate_bundled()
        store.migrate_bundled()
        self.assertFalse(previous.exists())
        for enabled in (False, True):
            for keep in (False, True):
                for startup in (False, True):
                    store.cleanup(dict(stt=False, conversation=enabled, tts=enabled, keep_models=keep),
                                  startup=startup)
        self.network.assert_not_called()
        self.assertEqual(store.stt_cache_size(), 0)
        self.assertTrue(edge.check(edge.CONVERSATION, self.files))
        self.assertEqual(snapshot.read_bytes(), b"snapshot")
        for graph in graphs:
            self.assertEqual(graph.read_bytes(), b"optimized")


if __name__ == "__main__":
    unittest.main()
