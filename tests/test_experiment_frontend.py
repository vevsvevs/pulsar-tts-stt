"""Fast, offline unit tests; real SDK and voice tests are in the experiment CI."""
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from experiment_frontend import Frontend, piper_spelling, sdk_spelling
from gigaedge_models import prepare
from model_ready import ready_path
from worker import Worker


class FrontendTests(unittest.TestCase):
    def test_accent_conversions(self):
        self.assertEqual(piper_spelling("з+амок, зам+ок, всё, вс+ё"), "за́мок, замо́к, всё, всё")
        self.assertEqual(sdk_spelling("за́мок, замо́к"), "з+амок, зам+ок")
        self.assertEqual(sdk_spelling("12 + 3"), "12 + 3")

    def test_length_framed_bridge(self):
        with tempfile.TemporaryDirectory() as work:
            script = Path(work) / "fake"
            script.write_text(
                "#!/usr/bin/env python3\n"
                "import sys,struct\n"
                "r,w=sys.stdin.buffer,sys.stdout.buffer\n"
                "w.write(struct.pack('<I',0x47465431)); w.flush()\n"
                "while head:=r.read(4):\n"
                " n=struct.unpack('<I',head)[0]; data=r.read(n)\n"
                " w.write(struct.pack('<I',len(data))+data); w.flush()\n")
            script.chmod(0o755)
            client = Frontend(work, binary=str(script), stages="hu", threads=2)
            try:
                self.assertEqual(client.normalize("за́мок"), "за́мок")
                self.assertEqual(client.normalize("зам+ок"), "замо́к")
                with self.assertRaises(ValueError):
                    client.normalize("а" * 32001)
            finally:
                client.close()
            self.assertIsNotNone(client.process.poll())

    def test_text_cache_never_downloads_acoustic_weights(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            lock = root / "lock.json"
            items = {"model/config.yaml": b"config", "model/text/ru/stress.dict": b"dict",
                     "model/models/bert.onnx.data": b"weights"}
            lock.write_text(json.dumps({"ai-sage/GigaEdge-Models": {"revision": "a" * 40,
                "files": {"tts/" + name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                          for name, data in items.items()}}}))
            def download(url, path, metadata):
                name = url.split("/tts/", 1)[1]
                self.assertIn(name, items)
                self.assertNotIn("/models/", name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(items[name])
            with patch("gigaedge_models.download", side_effect=download) as fetch:
                folder = prepare("tts", root, lock, text_only=True)
                self.assertEqual(folder.name, "tts")
                self.assertFalse((folder / "model/models/bert.onnx.data").exists())
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(prepare("tts", root, lock, text_only=True), folder)
                self.assertEqual(fetch.call_count, 2)
                full = root / "tts"
                for name, data in items.items():
                    path = full / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                self.assertEqual(prepare("tts", root, lock, text_only=True), full)
                self.assertEqual(fetch.call_count, 2)

    def test_lazy_model_measurement_ignores_socket_and_stale_pid(self):
        with tempfile.TemporaryDirectory() as work:
            for name in ("tts", "stt"):
                w = Worker(name, name, work, 0)
                w.process = Mock(pid=42, returncode=None)
                w.started = time.monotonic() - 3
                w.ready = True
                self.assertIsNone(w.status()["startup_seconds"])
                marker = ready_path(w.socket)
                marker.write_text(f"43 {w.started+2}")
                self.assertIsNone(w.status()["startup_seconds"])
                marker.write_text(f"42 {w.started+2}")
                self.assertEqual(w.status()["startup_seconds"], 2.0)
                marker.write_text(f"42 {w.started+2.9}")
                self.assertEqual(w.status()["startup_seconds"], 2.0)


if __name__ == "__main__":
    unittest.main()
