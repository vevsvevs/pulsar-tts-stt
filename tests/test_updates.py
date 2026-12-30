"""Offline regression tests for the updater; no live downloads or git writes."""
import contextlib
import hashlib
import io
import tarfile
import json
import os
import runpy
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import update_scan
from gigaam_quality import variants


def wheel(name, cpu, version="2.0", python="cp312", platform=None, yanked=False):
    return {"filename":f"{name}-{version}-{python}-{python}-{platform or 'manylinux_2_28_'+cpu}.whl",
            "packagetype":"bdist_wheel","yanked":yanked,"requires_python":">=3.10",
            "digests":{"sha256":hashlib.sha256((name+cpu+version).encode()).hexdigest()}}


class Updates(unittest.TestCase):
    def test_both_target_cpus(self):
        info={"releases":{"2.0":[wheel("demo","x86_64")],
                          "1.5":[wheel("demo","x86_64","1.5"),wheel("demo","aarch64","1.5")],
                          "3.0":[wheel("demo","x86_64","3.0",platform="manylinux_2_39_x86_64"),wheel("demo","aarch64","3.0")]}}
        vers=list(update_scan.version_candidates(info,"1.0"))
        self.assertEqual([v for v,_ in vers],["1.5"])
        self.assertEqual(set(vers[0][1]),{"x86_64","aarch64"})

    def test_notes_use_applied_versions_only(self):
        info = {"info": {"version": "2.0"}, "releases": {
            "2.0": [wheel("demo", "x86_64")],
            "1.5": [wheel("demo", cpu, "1.5") for cpu in update_scan.CPUS]}}
        notes, reports = [], []
        with tempfile.TemporaryDirectory() as work:
            pin = Path(work)/"test.lock"
            pin.write_text("demo==1.0 --hash=sha256:" + "0"*64 + "\n")
            with patch.object(update_scan, "LOCKS", [pin]):
                update_scan.update_locks({}, {}, reports, notes, {"demo": info})
                self.assertIn("demo==1.5", pin.read_text())
                self.assertFalse(any("2.0" in line for line in reports))
                self.assertEqual(notes, ["demo — 1.0 → 1.5"])
                update_scan.update_locks({}, {}, reports, notes, {"demo": info})
                self.assertEqual(len(notes), 1)
        old = "## 1.1.3\n\n- Previous\n"
        new = update_scan.changelog(old, "1.1.4", notes)
        self.assertEqual(new, "## 1.1.4\n\n- Обновлены базовые компоненты приложения.\n\n" + old)
        self.assertEqual(update_scan.changelog(new, "1.1.4", []), new)

    def test_grouped_notes_preserve_manual_drafts_and_published_history(self):
        release = "## 1.1.2\n\n- Stable\n"
        draft = "## 1.1.3\n\n### После обновления\n\nСохраните настройки.\n\n"
        changes = ["Mitrokun (RUAccent) — 83aff7555db4 → 0953d35fcc3e",
                   "numpy — 2.5.5 → 2.6.0", "piper-tts — 1.9.2 → 1.9.3", "CMake — 1 → 2"]
        actual = update_scan.changelog(draft + release, "1.1.4", changes, stable="1.1.2")
        self.assertEqual(actual, "## 1.1.4\n\n### После обновления\n\nСохраните настройки.\n\n"
                                 "- Обновлены компоненты синтеза речи и обработки текста.\n\n" + release)
        self.assertEqual(update_scan.changelog(actual, "1.1.4", changes, stable="1.1.2"), actual)

    def test_scheduled_scan_preserves_released_notes_and_reports_exact_changes(self):
        root = Path.cwd()
        published = (root / "CHANGELOG.md").read_text()
        previous = published.splitlines()[0].removeprefix("## ")
        major, minor, patch_number = previous.split(".")
        target = f"{major}.{minor}.{int(patch_number) + 1}"
        changes = []

        def scan(pins, reports, applied, scope):
            applied.extend(changes)
            return []

        with tempfile.TemporaryDirectory() as work, contextlib.chdir(work), \
                patch.object(update_scan, "scan", side_effect=scan), \
                patch("urllib.request.urlopen", side_effect=AssertionError("network")), \
                patch.dict(os.environ, SCAN_UPSTREAM="true", UPDATE_SCOPE="asr", FORCE_PATCH="false",
                           PREVIOUS_VERSION=previous, TARGET_VERSION=target,
                           GITHUB_STEP_SUMMARY="summary", GITHUB_OUTPUT="output"), \
                contextlib.redirect_stdout(io.StringIO()):
            Path("lite").mkdir()
            Path("pulsar").mkdir()
            for name in ("lite/sources.json", "pulsar/repository.md", "config.yaml", "CHANGELOG.md"):
                shutil.copyfile(root / name, name)
            runpy.run_path(str(root / "lite/watch.py"))
            self.assertIn("changed=false", Path("output").read_text())
            self.assertEqual(Path("CHANGELOG.md").read_text(), published)
            self.assertEqual(Path("config.yaml").read_bytes(), (root / "config.yaml").read_bytes())

            changes.extend(["onnx-asr — 0.13.0 → 0.14.0", "GigaAM v5 INT8 — новая модель → 123456abcdef"])
            Path("output").write_text("")
            runpy.run_path(str(root / "lite/watch.py"))
            self.assertIn("changed=true", Path("output").read_text())
            self.assertIn("errors=false", Path("output").read_text())
            self.assertEqual(Path("CHANGELOG.md").read_text(),
                             f"## {target}\n\n- Обновлены компоненты распознавания речи.\n"
                             "- Добавлена модель распознавания речи GigaAM v5.\n\n" + published)
            for change in changes:
                self.assertIn(change, Path("report.md").read_text())

    def test_manual_candidate_without_network(self):
        root = Path.cwd()
        with tempfile.TemporaryDirectory() as work, contextlib.chdir(work), \
                patch("urllib.request.urlopen", side_effect=AssertionError("network")), \
                patch.dict(os.environ, SCAN_UPSTREAM="false", FORCE_PATCH="true",
                           PREVIOUS_VERSION="1.1.2", TARGET_VERSION="1.1.4",
                           GITHUB_STEP_SUMMARY="summary", GITHUB_OUTPUT="output"), \
                contextlib.redirect_stdout(io.StringIO()):
            Path("lite").mkdir()
            Path("pulsar").mkdir()
            shutil.copyfile(root/"lite/sources.json", "lite/sources.json")
            Path("pulsar/repository.md").write_text("ghcr.io/vevsvevs/pulsar-tts-stt:1.1.3\n")
            Path("config.yaml").write_text('version: "1.1.3"\n')
            Path("pulsar/next.md").write_text("- New\n- Also new\n")
            log = Path("CHANGELOG.md")
            log.write_text("## 1.1.3\n\n- Dev\n\n## 1.1.2\n\n- Stable\n")
            runpy.run_path(str(root / "lite/watch.py"))
            self.assertIn("errors=false", Path("output").read_text())
            self.assertIn("changed=true", Path("output").read_text())
            self.assertFalse(Path("pulsar/next.md").exists())
            self.assertEqual(log.read_text(), "## 1.1.4\n\n- New\n- Also new\n\n- Dev\n\n## 1.1.2\n\n- Stable\n")
            self.assertEqual(Path("config.yaml").read_text(), 'version: "1.1.4"\n')
            self.assertTrue(Path("pulsar/repository.md").read_text().endswith(":1.1.4\n"))

    def test_apt_target_versions_and_architecture(self):
        old = dict.fromkeys(('amd64', 'arm64'), ["Inst libfoo [0.8] (1.0 Debian [all])"])
        new = {arch: ["Inst libfoo (1.1 Debian [all])"] for arch in old}
        new["arm64"].append("Inst bar (1:2.0+deb12u1 Debian [arm64])")
        self.assertEqual(update_scan.debian_changes(old, new),
                         ["Debian · libfoo — 1.0 → 1.1", "Debian · bar (arm64) — нет в плане apt → 1:2.0+deb12u1"])
        current = json.loads(Path("lite/debian-packages.json").read_text())
        self.assertEqual(update_scan.debian_changes(current, current), [])

    def test_debian_only_triggers_build_and_keeps_details_in_report(self):
        root = Path.cwd()
        with tempfile.TemporaryDirectory() as work, contextlib.chdir(work), \
                patch.object(update_scan, "scan", return_value=[]), \
                patch.dict(os.environ, SCAN_UPSTREAM="true", UPDATE_SCOPE="base", FORCE_PATCH="false",
                           PREVIOUS_VERSION="1.1.2", TARGET_VERSION="1.1.3",
                           GITHUB_STEP_SUMMARY="summary", GITHUB_OUTPUT="output"), \
                contextlib.redirect_stdout(io.StringIO()):
            Path("lite").mkdir()
            Path("pulsar").mkdir()
            for name in ("sources.json", "update_sources.json"):
                shutil.copyfile(root/"lite"/name, Path("lite")/name)
            base = json.loads(Path("lite/update_sources.json").read_text())["python_base"]
            for arch in ("amd64", "arm64"):
                folder = Path("inventory", arch)
                folder.mkdir(parents=True)
                (folder/"base.txt").write_text(base["tag"]+"@"+base["digest"])
                (folder/"packages.json").write_text(json.dumps([f"Inst libfoo (1.0 Debian [{arch}])"]))
            Path("pulsar/repository.md").write_text("ghcr.io/vevsvevs/pulsar-tts-stt:1.1.3\n")
            Path("config.yaml").write_text('version: "1.1.3"\n')
            log = Path("CHANGELOG.md")
            current = "## 1.1.3\n\n- Dev\n\n## 1.1.2\n\n- Stable\n"
            log.write_text(current)
            runpy.run_path(str(root / "lite/watch.py"))
            self.assertIn("errors=false", Path("output").read_text())
            self.assertIn("changed=true", Path("output").read_text())
            self.assertIn("libfoo", Path("lite/debian-packages.json").read_text())
            self.assertIn("Debian · libfoo", Path("report.md").read_text())
            self.assertEqual(log.read_text(), current)

    def test_yanked_python_and_universal(self):
        bad=wheel("demo","x86_64",yanked=True)
        self.assertIsNone(update_scan.file_score(bad,"x86_64"))
        bad=wheel("demo","x86_64",python="cp313")
        self.assertIsNone(update_scan.file_score(bad,"x86_64"))
        pure={"filename":"demo-2.0-py3-none-any.whl","packagetype":"bdist_wheel",
              "digests":{"sha256":"a"*64},"requires_python":">=3.12"}
        self.assertEqual(set(next(update_scan.version_candidates({"releases":{"2.0":[pure]}},"1.0"))[1]),set(update_scan.CPUS))
        pure["requires_python"]=">=3.13"
        self.assertEqual(list(update_scan.version_candidates({"releases":{"2.0":[pure]}},"1.0")),[])

    def test_future_generation_detection_and_expected_graphs(self):
        self.assertEqual(set(variants(5)),{"v5_ctc","v5_e2e_ctc","v5_rnnt","v5_e2e_rnnt"})
        self.assertEqual(variants(5)["v5_e2e_rnnt"][2],("v5_rnnt_encoder","v5_rnnt_e2e_decoder","v5_rnnt_e2e_joint"))

    def test_hub_immutable_digest(self):
        with patch.object(update_scan,"get",side_effect=[{"sha":"a"*40},{"sha":"a"*40,"siblings":[{"rfilename":"weights.onnx","lfs":{"sha256":"b"*64,"size":123}}]}]) as get:
            tip,files=update_scan.hub_info("org/model")
            self.assertIn("/revision/"+"a"*40,get.call_args.args[0])
            self.assertEqual(update_scan.hub_file("org/model",tip,"weights.onnx",files["weights.onnx"]),{"sha256":"b"*64,"size":123})
        with self.assertRaises(ValueError):
            update_scan.hub_file("org/model","a"*40,"../bad",{"lfs":{"sha256":"b"*64,"size":1}})

    def test_lock_continuations(self):
        lock='cmake==3.31.10 \\\n    --hash=sha256:'+'1'*64+' \\\n    --hash=sha256:'+'2'*64+'\npip==25.0.1 --hash=sha256:'+'3'*64+'\n'
        matches=list(update_scan.REQ.finditer(lock))
        self.assertEqual(len(matches),2)
        self.assertIn("2"*64,matches[0].group(0))
        self.assertNotIn("pip==",matches[0].group(0))

    def test_frontend_fork_contract(self):
        from check_frontend_inputs import REQUIRED,validate_fork
        rev='a'*40
        with tempfile.TemporaryDirectory() as work:
            archive=Path(work)/'fork.tar.gz'
            def write(missing=None):
                with tarfile.open(archive,'w:gz') as tar:
                    for name,(cls,methods) in REQUIRED.items():
                        source='class '+cls+':\n'+''.join(
                            '    async def '+m+'(self): pass\n' for m in sorted(methods)
                            if (name,m)!=missing)
                        if name == "handler.py" and missing != (name, "preprocess_text_for_stress"):
                            source += "def preprocess_text_for_stress(text, model): pass\n"
                        data=source.encode()
                        member=tarfile.TarInfo('espeak-ng-data-'+rev+'/wyoming_piper_accent/2.0+/'+name)
                        member.size=len(data)
                        tar.addfile(member,io.BytesIO(data))
            write()
            self.assertTrue(validate_fork(archive,rev))
            write(('handler.py','_flush_buffer'))
            with self.assertRaisesRegex(ValueError,'_flush_buffer'):
                validate_fork(archive,rev)
            write(("handler.py", "preprocess_text_for_stress"))
            with self.assertRaisesRegex(ValueError, "preprocess_text_for_stress"):
                validate_fork(archive,rev)

    def test_profiles_include_upstream_dictionary_and_baked_llm(self):
        from check_frontend_inputs import profile_files, catalog_report
        from install_profiles import FOLDER, SILERO, SILERO_REV
        files = profile_files()
        self.assertTrue({FOLDER + name for name in SILERO if name != "ru_dict"} <= files.keys())
        self.assertIn("espeak-ng-data/ru_dict", files)
        report = catalog_report()
        self.assertIn(SILERO_REV[:12], report)
        self.assertIn("Conversation", report)

    def test_edge_ignores_unrelated_changes_and_checks_baked_manifest(self):
        registry = json.loads(update_scan.REGISTRY.read_text())
        path = Path("runtime/gigaedge_models.json")
        data = json.loads(path.read_text())
        notice = Path("THIRD_PARTY_NOTICES")
        text = notice.read_text()
        repo = "ai-sage/GigaEdge-LLM"
        files = {name: {"lfs": meta.copy()} for name,meta in data[repo]["files"].items()}
        files["README.md"] = {}
        tip = "b"*40
        with tempfile.TemporaryDirectory() as work, contextlib.chdir(work), \
                patch.object(update_scan, "hub_info", side_effect=lambda r:
                             (tip, files) if r == repo else (data[r]["revision"], {})):
            path.parent.mkdir()
            path.write_text(json.dumps(data))
            notice.write_text(text)
            changes = []
            update_scan.update_hub(registry, [], changes, asr=False)
            self.assertFalse(changes)
            files["function_calling/model/new.gguf"] = {}
            with self.assertRaisesRegex(ValueError, "manifest"):
                update_scan.update_hub(registry, [], changes, asr=False)
            self.assertEqual(json.loads(path.read_text()), data)
            del files["function_calling/model/new.gguf"]
            files["function_calling/model/function_calling.gguf"]["lfs"]["sha256"] = "a"*64
            update_scan.update_hub(registry, [], changes, asr=False)
            self.assertEqual(changes, [f"GigaEdge Conversation — {data[repo]['revision'][:12]} → {tip[:12]}"])
            self.assertEqual(json.loads(path.read_text())[repo]["revision"], tip)
            self.assertIn(f"/{repo}/tree/{tip}", notice.read_text())

    def test_small_inventory_and_cache(self):
        import ruaccent_models as small
        self.assertEqual(len(small.FILES),13)
        self.assertTrue(all(n.startswith(("stress_small/","homograph_small/"))
                            or n=="stress_patch.json.gz" for n in small.FILES))
        with tempfile.TemporaryDirectory() as work:
            root=Path(work)
            lock=root/"lock.json"
            meta={"sha256":hashlib.sha256(b"x").hexdigest(),"size":1}
            files=dict.fromkeys(small.FILES,meta)
            data={"revision":"a"*40,"files":files}
            lock.write_text(json.dumps(data))
            def download(url,dest,metadata):
                self.assertIn("/resolve/"+"a"*40+"/",url)
                dest.parent.mkdir(parents=True,exist_ok=True)
                dest.write_bytes(b"x")
            with patch.object(small,'download',side_effect=download) as fetch:
                folder=small.prepare(root,lock)
                self.assertEqual(fetch.call_count,13)
                self.assertEqual(small.prepare(root,lock),folder)
                self.assertEqual(fetch.call_count,13)
                (folder/"stress_small/meta.json").write_bytes(b"y")
                small.prepare(root,lock)
                self.assertEqual(fetch.call_count,14)
            files["../bad"]=meta
            with self.assertRaises(ValueError):
                small.validate(data)

    def test_small_ignores_unrelated_hub_weights(self):
        import ruaccent_models as small
        data=json.loads(small.LOCK.read_text())
        files={n:{"lfs":meta} for n,meta in data["files"].items()}
        files["another_tier/model.onnx"]={}
        changes=[]
        with patch.object(update_scan,"hub_info",return_value=("b"*40,files)):
            update_scan.update_small([],changes)
            self.assertFalse(changes)
            files.pop("stress_small/model.onnx")
            with self.assertRaises(ValueError):
                update_scan.update_small([],changes)

    def test_pinned_asr_update_and_missing_graph(self):
        import tempfile
        data = Path("runtime/gigaam_catalog.json").read_text()
        current = json.loads(data)["models"]["4"]
        entries = {name: {"lfs": meta} for name,meta in current["files"].items()}
        with tempfile.TemporaryDirectory() as work, patch.object(update_scan, "get", return_value=[]), \
                patch.object(update_scan, "hub_info", return_value=("b"*40,entries)):
            path = Path(work)/"catalog"
            path.write_text(data)
            changes = []
            update_scan.update_gigaam([], changes, path)
            self.assertFalse(changes)
            current["files"]["v4_ctc.int8.onnx"]["sha256"] = "a"*64
            update_scan.update_gigaam([], changes, path)
            self.assertIn("GigaAM v4 INT8 — " + current["revision"][:12] + " → " + "b"*12, changes)
            expected = dict(current, revision="b"*40)
            self.assertEqual(json.loads(path.read_text())["models"]["4"],expected)
            path.write_text(data)
            entries.pop("v4_ctc.int8.onnx")
            with self.assertRaises(ValueError):
                update_scan.update_gigaam([], [], path)
            self.assertEqual(path.read_text(), data)

    def test_runtime_constraints(self):
        cache = {"sympy": {"info": {"version": "1.14.0", "requires_dist": ["mpmath>=1.1,<1.4"]}}}
        spec = update_scan.dependency_range("sympy", "1.14.0", "mpmath", cache)
        self.assertIn("1.3.0", spec)
        self.assertNotIn("1.4.0", spec)

    def test_only_silero_needs_torch(self):
        pins={"silero_torch":"2.3"}
        cpu=dict.fromkeys(update_scan.CPUS)
        with patch.object(update_scan,"cpu_wheels",return_value={update_scan.Version("2.3"):cpu}) as wheel:
            update_scan.update_torch(pins,[],[])
            wheel.assert_called_once_with("torch")

    def test_voice_overrides_are_current(self):
        policy=json.loads(Path("lite/upstream.json").read_text())
        for path,prior in policy["files"].items():
            self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                             policy.get("local_overrides",{}).get(path,prior),path)


if __name__=="__main__":
    unittest.main()
