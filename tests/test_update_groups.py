"""Exercise the dependency selector on copies of the real inventories, offline."""
import json
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from update_groups import classify, MANIFESTS


def changed(path, edit):
    source = (ROOT / path).read_bytes()
    obj = json.loads(source)
    edit(obj)
    return classify(path, source, json.dumps(obj).encode())


def bump(meta):
    meta["sha256"] = "0" * 64


class UpdateGroups(unittest.TestCase):
    def test_release_metadata(self):
        config = (ROOT / "config.yaml").read_bytes()
        version = re.sub(rb'^version: ".*"$', b'version: "100.0.0"', config, flags=re.M)
        self.assertEqual(classify("config.yaml", config, version), set())
        self.assertEqual(classify("config.yaml", config, version + b"other: true\n"), {"all"})
        self.assertEqual(classify("pulsar/next.md", b"- a", None), set())
        self.assertEqual(classify("THIRD_PARTY_NOTICES", b"a", b"b"), set())
        self.assertIsNone(classify("runtime/monitor.py", b"a", b"b"))

    def test_platform_and_unsafe_changes(self):
        for path in ("lite/debian-packages.json", "native/gigaedge/preset.cmake",
                     "runtime/native/build.sh", "requirements/build.lock", "requirements/new.lock"):
            self.assertEqual(classify(path, b"x", b"y"), {"all"}, path)
        for path in sorted(MANIFESTS):
            with self.subTest(path=path):
                self.assertEqual(changed(path, lambda m: m.update(future="value")), {"all"})
                source = (ROOT / path).read_bytes()
                for bad in (None, b"[]", b"{", b'{"a":1,"a":2}'):
                    self.assertEqual(classify(path, source, bad), {"all"})

    def test_native_bridges(self):
        for name in ("conversation.cpp", "scene.inc", "scene_cache.py"):
            self.assertEqual(classify("native/gigaedge/" + name, b"x", b"y"), {"agent", "cpu"})
        for name in ("speech_dynamics.h", "tts.cpp", "prepared_acoustic.h", "text_frontend.h"):
            self.assertEqual(classify("native/gigaedge/" + name, b"x", b"y"),
                             {"edge", "frontend", "lifecycle"})

    def test_registry(self):
        path = "lite/update_sources.json"
        self.assertEqual(changed(path, lambda m: m["python_base"].update(digest="new")), {"all"})
        self.assertEqual(changed(path, lambda m: m.update(native_cmake="99.0")), {"all"})
        self.assertEqual(changed(path, lambda m: m["sdk"].update(repository="other")), {"all"})
        self.assertEqual(changed(path, lambda m: m["sdk"].update(revision="0"*40)),
                         {"frontend", "agent", "cpu", "lifecycle"})
        self.assertEqual(changed(path, lambda m: m.update(silero_torch="99.0")), {"frontend"})

    def test_voice_and_normalizer_pins(self):
        for key in ("normalizer", "num2words", "espeak", "piper"):
            self.assertEqual(changed("lite/sources.json", lambda m: m[key].update(sha="0"*64)),
                             {"frontend"}, key)
        self.assertEqual(changed("lite/sources.json", lambda m: m["previous"].update(voice="0"*64)),
                         {"alisa"})
        self.assertEqual(changed("voices/alisa/manifest.json", lambda m: m.update(epoch=77777)), {"alisa"})
        self.assertEqual(changed("runtime/ruaccent_models.json",
                                 lambda m: bump(m["files"]["stress_small/model.onnx"])), {"frontend"})
        path = "lite/upstream.json"
        self.assertEqual(changed(path, lambda m: m["files"].update({"runtime/units_ru.py": "0"*64})),
                         {"frontend"})
        self.assertEqual(changed(path, lambda m: m["files"].update({"runtime/native/build.sh": "0"*64})),
                         {"all"})
        self.assertEqual(classify("runtime/units_ru.py", b"x", b"y"), {"frontend"})
        self.assertEqual(classify("voices/alisa/SHA256SUMS", b"x", b"y"), {"alisa"})

    def test_edge_inventory(self):
        path = "runtime/gigaedge_models.json"
        tts, agent = "ai-sage/GigaEdge-Models", "ai-sage/GigaEdge-LLM"

        def update(repo, name):
            def edit(data):
                data[repo]["revision"] = "0"*40
                bump(data[repo]["files"][name])
            return edit

        voice = update(tts, "tts/model/models/decoder.onnx")
        text = update(tts, "tts/model/text/ru/english.dict")
        llm = update(agent, "function_calling/model/function_calling.gguf")
        self.assertEqual(changed(path, voice), {"edge"})
        self.assertEqual(changed(path, text), {"frontend"})
        self.assertEqual(changed(path, llm), {"agent", "cpu"})
        self.assertEqual(changed(path, lambda m: (text(m), llm(m))), {"frontend", "agent", "cpu"})
        self.assertEqual(changed(path, update(tts, "core/config.yaml")), {"all"})
        self.assertEqual(changed(path, lambda m: m[tts].update(extra=True)), {"all"})

    def test_recognition_catalog(self):
        self.assertEqual(classify("runtime/gigaam.py", b"x", b"y"), {"stt"})
        path = "runtime/gigaam_catalog.json"
        self.assertEqual(changed(path, lambda m: bump(m["models"]["4"]["files"]["v4_ctc.int8.onnx"])),
                         {"stt"})
        def add_model(catalog):
            catalog["models"]["99"] = json.loads(json.dumps(catalog["models"]["4"]).replace("v4", "v99"))

        self.assertEqual(changed(path, add_model), {"stt"})
        self.assertEqual(changed(path, lambda m: m["models"]["4"]["parts"].update(extra=[])), {"all"})

    def test_pins_both_architectures(self):
        for arch in ("amd64", "arm64"):
            path = f"requirements/runtime-{arch}.lock"
            base = (ROOT / path).read_bytes()
            for package, group in ((b"torch @ ", "frontend"), (b"piper-tts==", "frontend"),
                                   (b"onnxruntime==", "all"), (b"numpy==", "all")):
                # The architecture wheel hash may change without a version bump.
                new = re.sub(rb"(?m)^(" + package + rb".*--hash=sha256:)[a-f0-9]{64}$",
                             rb"\g<1>" + b"0"*64, base)
                self.assertEqual(classify(path, base, new), {group}, (arch, package))

    def test_combined_and_unknown_pins(self):
        path = "requirements/common.lock"
        base = (ROOT / path).read_bytes()
        new = base.replace(b"websocket-client==", b"websocket-client==1")
        web = {"agent", "recognition", "boot"}
        self.assertEqual(classify(path, base, new), web)
        new = new.replace(b"onnx-asr==", b"onnx-asr==1").replace(b"ruaccent==", b"ruaccent==1")
        self.assertEqual(classify(path, base, new), web | {"stt", "frontend"})
        for extra in (new.replace(b"wyoming==", b"wyoming==1"), new + b"-r other.lock\n",
                      new + b"unknown==1 --hash=sha256:" + b"1"*64 + b"\n", new + new):
            self.assertEqual(classify(path, base, extra), {"all"})
        line = b"unknown==1 --hash=sha256:" + b"a"*64
        self.assertEqual(classify(path, line, line.replace(b"==1", b"==2")), {"all"})
        pin = b"ml_dtypes==1 \\\n   --hash=sha256:" + b"1"*64 + b" \\\n   --hash=sha256:" + b"2"*64
        self.assertEqual(classify("lite/convert.lock", pin, pin.replace(b"==1", b"==2")), {"frontend"})


if __name__ == "__main__":
    unittest.main()
