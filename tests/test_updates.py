"""Offline regression tests for the updater; no live downloads or git writes."""
import hashlib
import io
import tarfile
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import update_scan
from gigaam_export import variants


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
        source='_MODEL_HASHES={"v4_ctc":"a","v4_rnnt":"b","v5_ctc":"c","v5_rnnt":"d","v6_ctc":"e"}'
        self.assertEqual(update_scan.model_generations(source),[4,5])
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
                        data=source.encode()
                        member=tarfile.TarInfo('espeak-ng-data-'+rev+'/wyoming_piper_accent/2.0+/'+name)
                        member.size=len(data)
                        tar.addfile(member,io.BytesIO(data))
            write()
            self.assertTrue(validate_fork(archive,rev))
            write(('handler.py','_flush_buffer'))
            with self.assertRaisesRegex(ValueError,'_flush_buffer'):
                validate_fork(archive,rev)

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

    def test_export_pair_and_compatible_omegaconf(self):
        cache={"hydra-core":{"info":{"version":"1.3.8","requires_dist":["omegaconf>=2.2,<2.4"]}}}
        spec=update_scan.dependency_range("hydra-core","1.3.8","omegaconf",cache)
        self.assertIn("2.3.1",spec)
        self.assertNotIn("2.4.0",spec)
        pins={"export_packages":{"torch":"2.1","torchaudio":"2.1"},"silero_torch":"2.3"}
        cpu=dict.fromkeys(update_scan.CPUS)
        v=update_scan.Version
        with patch.object(update_scan,"cpu_wheels",side_effect=[
                {v("2.3"):cpu,v("2.2"):cpu,v("2.1"):cpu},{v("2.2"):cpu,v("2.1"):cpu}]), \
             patch.object(update_scan,"audio_requirement",return_value=update_scan.SpecifierSet(">=2.2")):
            update_scan.update_torch(pins,[],[])
            self.assertEqual(pins["export_packages"],{"torch":"2.3","torchaudio":"2.2"})

    def test_audio_metadata(self):
        import zipfile
        data=io.BytesIO()
        with zipfile.ZipFile(data,"w") as archive:
            archive.writestr("torchaudio.dist-info/METADATA","Requires-Dist: torch>=2.11\n")
        digest=hashlib.sha256(data.getvalue()).hexdigest()
        data.seek(0)
        with patch.object(update_scan.urllib.request,"urlopen",return_value=data):
            spec=update_scan.audio_requirement(("https://example.invalid",digest))
        self.assertIn("2.16.0+cpu",spec)
        self.assertNotIn("2.10.0+cpu",spec)

    def test_voice_overrides_are_current(self):
        policy=json.loads(Path("lite/upstream.json").read_text())
        for path,prior in policy["files"].items():
            self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                             policy.get("local_overrides",{}).get(path,prior),path)


if __name__=="__main__":
    unittest.main()
