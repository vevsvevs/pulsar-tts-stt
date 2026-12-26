"""One-off probe of ONNX Runtime's own serialization + mapped initializers.
No retraining, quantization or disabled prepacking. No original files edited.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import bench

OUT = Path('/results')
CACHE = OUT / 'derived-models'
CACHE.mkdir(exist_ok=True)
MODE = sys.argv[2] if len(sys.argv)>2 else 'baseline'
PRESSURE = int(os.environ.get('LAB_PRESSURE_MIB','0'))
REPEAT = int(os.environ.get('LAB_REPEAT','0'))
# bench.alisa spawns the server via bench.__file__.
bench.__file__ = __file__

def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()

def signature(session):
    def spec(tensors):
        return [[x.name, x.type, x.shape] for x in tensors]
    return [spec(session.get_inputs()), spec(session.get_outputs())]

def instrument(mode):
    import onnxruntime as ort
    ort.set_seed(13579)
    if mode=='baseline':
        return
    original = ort.InferenceSession
    class Session(original):
        def __init__(self,path_or_bytes,sess_options=None,*args,**kwargs):
            path = Path(path_or_bytes) if isinstance(path_or_bytes,(str,Path)) else None
            if (path is None or path.suffix!='.onnx' or
                    not str(path).startswith(('/voice/','/opt/stress/','/data/bench-stt/'))):
                # The onnx-asr frontend must never inherit an export filename.
                assert sess_options is None or not sess_options.optimized_model_filepath
                super().__init__(path_or_bytes,sess_options,*args,**kwargs)
                return
            digest=hashlib.sha256(str(path).encode()).hexdigest()[:20]
            target=CACHE/(digest+'-'+path.name)
            data=CACHE/(target.name+'.data')
            meta=CACHE/(target.name+'.json')
            opts=sess_options if sess_options is not None else ort.SessionOptions()
            previous=opts.optimized_model_filepath
            assert not previous, 'unexpected prior export path'
            if mode=='external-save':
                # SessionOptions is shared by onnx-asr's encoder, decoder,
                # joint and frontend. Restore the output path even on failure.
                assert not target.exists() and not data.exists()
                opts.optimized_model_filepath=str(target)
                opts.add_session_config_entry('session.optimized_model_external_initializers_file_name',target.name+'.data')
                opts.add_session_config_entry('session.optimized_model_external_initializers_min_size_in_bytes','1024')
                opts.add_session_config_entry('session.save_external_prepacked_constant_initializers','1')
                actual=path_or_bytes
            elif mode=='external-load':
                saved=json.loads(meta.read_text())
                assert target.stat().st_size==saved['graph_bytes'] and data.stat().st_size==saved['weights_bytes'],target
                actual=str(target)
            else:
                raise ValueError(mode)
            t=time.perf_counter()
            try:
                super().__init__(actual,opts,*args,**kwargs)
            finally:
                # The config keys have no effect without an optimized output
                # path. Restore it before another session can use these options.
                if mode=='external-save':
                    opts.optimized_model_filepath=previous
            duration=time.perf_counter()-t
            sig=signature(self)
            if mode=='external-save':
                saved=dict(source=str(path),target=str(target),graph_bytes=target.stat().st_size,
                           weights_bytes=data.stat().st_size,graph_sha=sha(target),weights_sha=sha(data),
                           signature=sig)
                meta.write_text(json.dumps(saved))
            else:
                assert sig==saved['signature'], (path,sig,saved['signature'])
            info=dict(mode=mode,source=str(path),target=str(target),graph_bytes=target.stat().st_size,
                      weights_bytes=data.stat().st_size,seconds=duration,signature=sig)
            print('EXTERNAL_SESSION '+json.dumps(info),flush=True)
            with (OUT/'external-sessions.jsonl').open('a') as f:
                f.write(json.dumps(info)+'\n')
    ort.InferenceSession=Session

def check_cache():
    entries=list(CACHE.glob('*.json'))
    assert len(entries)>=7, 'missing serialized sessions'
    for f in entries:
        d=json.loads(f.read_text())
        model=Path(d['target'])
        data=model.with_name(model.name+'.data')
        assert model.stat().st_size==d['graph_bytes'] and sha(model)==d['graph_sha'], model
        assert data.stat().st_size==d['weights_bytes'] and sha(data)==d['weights_sha'], data
    print('Verified',len(entries),'derived model pairs, no overwritten graph or weights',flush=True)

def mapped(pid):
    group={}
    name=''
    for line in Path(f'/proc/{pid}/smaps').read_text().splitlines():
        if re.match(r'^[0-9a-f]+-[0-9a-f]+ ',line):
            fields=line.split(maxsplit=5)
            name=fields[5] if len(fields)==6 else ''
        elif line.startswith('Pss:') and name.startswith(str(CACHE)) and name.endswith('.data'):
            group[name]=group.get(name,0)+int(line.split()[1])/1024
    return group
old_snap=bench.snap
def snap(pid):
    row={**old_snap(pid),'mapped_derived_mib':sum(mapped(pid).values())}
    try:
        row['events']={k:int(v) for k,v in (l.split() for l in Path('/sys/fs/cgroup/memory.events').read_text().splitlines())}
        row['limit_mib']=int(Path('/sys/fs/cgroup/memory.max').read_text())/1048576
    except (OSError,ValueError):
        pass
    return row
bench.snap=snap

old_tts=bench.tts_request
async def synth(*args,**kwargs):
    result,audio=await old_tts(*args,**kwargs)
    result['audio_sha256']=hashlib.sha256(audio).hexdigest()
    return result,audio
bench.tts_request=synth

old_emit=bench.emit
def emit(row):
    row['onnx_mode']=MODE
    row['pressure_mib']=PRESSURE
    row['run_repeat']=REPEAT
    old_emit(row)
bench.emit=emit

def ballast():
    if not PRESSURE: return None
    # Fixed independent resident anonymous allocation, identical across
    # baseline and candidate. Kernel reclaims only this test cgroup's cache.
    proc=subprocess.Popen([sys.executable,'-c',
        'import sys,time; b=bytearray(int(sys.argv[1])*1048576); b[::4096]=bytes([1])*(len(b)//4096); print("ready",flush=True); time.sleep(3600)',
        str(PRESSURE)],stdout=subprocess.PIPE,text=True)
    assert proc.stdout.readline().strip()=='ready', 'ballast allocation failed'
    return proc

if __name__=='__main__':
    op=sys.argv[1]
    if op=='check-cache':
        check_cache()
    elif op=='alisa-server':
        instrument(MODE)
        bench.alisa_server('baseline',int(sys.argv[3]))
    else:
        p=ballast()
        try:
            if op=='alisa':
                asyncio.run(bench.alisa(MODE,int(sys.argv[3])))
            elif op=='stt':
                instrument(MODE)
                asyncio.run(bench.stt(sys.argv[3]))
            else: raise ValueError(op)
            assert p is None or p.poll() is None, 'ballast died'
        finally:
            if p is not None:
                p.terminate()
                p.wait(timeout=10)
