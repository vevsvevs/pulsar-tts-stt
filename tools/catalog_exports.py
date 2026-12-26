"""Publish only bundles that passed both native verification jobs.

Model releases are immutable prereleases, not HA app updates. The app
candidate references their exact archive and manifest digests.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from gigaam_export import variants, hash_file

def command(*args, **kw):
    return subprocess.check_output(args, **kw)

def publish(generation, exported, registry, catalog):
    source=exported/f"v{generation}"
    manifest=source/"manifest.json"
    data=json.loads(manifest.read_text())
    rev=registry["gigaam"]["revision"]
    wrapper=registry["gigaam"]["wrapper_revision"]
    if data["gigaam_revision"]!=rev or data["onnx_asr_revision"]!=wrapper or data["generation"]!=generation:
        raise ValueError("wrong export identity")
    selected=variants(generation)
    if set(data["models"])!=set(selected):
        raise ValueError("incomplete export")
    digest=hash_file(manifest)
    tag=f"models-gigaam-v{generation}-{rev[:12]}-{digest[:12]}"
    repo=os.environ["GITHUB_REPOSITORY"]
    with tempfile.TemporaryDirectory() as tmp:
        tmp=Path(tmp);work=tmp/"release";work.mkdir()
        shutil.copyfile(manifest,work/"manifest.json")
        shutil.copyfile(exported/"export-packages.txt",work/"export-packages.txt")
        bundle={}
        for key in selected:
            path=work/(key+".tar.gz")
            # GNU tar + gzip -n, matching previous immutability convention.
            with path.open("wb") as out:
                tar=subprocess.Popen(["tar","--sort=name","--mtime=@0","--owner=0","--group=0","--numeric-owner","-C",str(source),"-cf","-",key],stdout=subprocess.PIPE)
                try:
                    subprocess.run(["gzip","-n"],stdin=tar.stdout,stdout=out,check=True)
                finally:
                    tar.stdout.close()
                if tar.wait()!=0:
                    raise RuntimeError("tar failed")
            bundle[key]=[hash_file(path),path.stat().st_size]
        (work/"SHA256SUMS").write_text("".join(f"{hash_file(f)}  {f.name}\n" for f in sorted(work.iterdir())))
        files=[str(f) for f in work.iterdir()]
        exists=subprocess.run(["gh","release","view",tag,"--repo",repo],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0
        if not exists:
            subprocess.run(["gh","release","create",tag,"--repo",repo,"--target",os.environ["PLAN_SHA"],"--prerelease","--latest=false","--title",f"GigaAM v{generation} INT8 · {digest[:12]}","--notes",f"Verified original checkpoints and INT8 inference on AMD64 and ARM64. Run {os.environ['GITHUB_RUN_ID']}. Model assets only; not an app release.",*files],check=True)
        else:
            verify=tmp/"existing";verify.mkdir()
            subprocess.run(["gh","release","download",tag,"--repo",repo,"-D",str(verify)],check=True)
            for path in work.iterdir():
                if hash_file(path)!=hash_file(verify/path.name):
                    raise ValueError("Immutable release assets changed")
        catalog["exports"][str(generation)]={"revision":rev,"wrapper_revision":wrapper,"release":tag,"manifest_sha256":digest,"manifest_size":manifest.stat().st_size,"archives":bundle,
                                               "parts":{key:[vocab,*parts] for key,(_,vocab,parts) in selected.items()}}
    return tag

def update_schema():
    sys.path.insert(0,str(Path("runtime").resolve()))
    import gigaam
    path=Path("pulsar/config.yaml")
    body,n=re.subn(r'(?m)^  stt_model: "list\([^\n]*\)"$', '  stt_model: "list('+'|'.join(gigaam.MODELS)+')"',path.read_text())
    if n!=1:
        raise ValueError("STT schema not recognized")
    path.write_text(body)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--exported",type=Path,default=Path("exported"))
    parser.add_argument("--plan",required=True)
    args=parser.parse_args()
    plan=json.loads(args.plan)
    registry=json.loads(Path("lite/update_sources.json").read_text())
    path=Path("runtime/gigaam_catalog.json");catalog=json.loads(path.read_text())
    notice=Path("THIRD_PARTY_NOTICES")
    for generation in plan:
        tag=publish(generation,args.exported,registry,catalog)
        entry=f"\nGigaAM v{generation} INT8: official GigaAM / onnx-asr source pins and licenses in verified model release {tag}.\n"
        if entry not in notice.read_text():
            notice.write_text(notice.read_text()+entry)
    path.write_text(json.dumps(catalog,indent=2)+"\n")
    update_schema()
if __name__=="__main__":
    main()
