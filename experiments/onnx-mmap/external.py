"""One-off probe of ONNX Runtime's own serialization + mapped initializers.
No retraining, quantization or disabled prepacking. No original files edited.
"""
import asyncio
import hashlib
import json
from pathlib import Path
import sys
import time

import bench

OUT = Path('/results')
CACHE = OUT / 'derived-models'
CACHE.mkdir(exist_ok=True)
MODE = sys.argv[2] if len(sys.argv)>2 else 'baseline'
# bench.alisa spawns the server via bench.__file__.
bench.__file__ = __file__

def instrument(mode):
    import onnxruntime as ort
    if mode=='baseline':
        return
    original = ort.InferenceSession
    class Session(original):
        def __init__(self,path_or_bytes,sess_options=None,*args,**kwargs):
            path = Path(path_or_bytes) if isinstance(path_or_bytes,(str,Path)) else None
            if (path is None or path.suffix!='.onnx' or
                    not str(path).startswith(('/voice/','/opt/stress/','/data/bench-stt/'))):
                super().__init__(path_or_bytes,sess_options,*args,**kwargs)
                return
            digest=hashlib.sha256(str(path).encode()).hexdigest()[:20]
            target=CACHE/(digest+'-'+path.name)
            opts=sess_options if sess_options is not None else ort.SessionOptions()
            if mode=='external-save':
                # Store exactly the optimized representation selected by this
                # session on this machine. Retain the application's own options.
                opts.optimized_model_filepath=str(target)
                opts.add_session_config_entry('session.optimized_model_external_initializers_file_name',target.name+'.data')
                opts.add_session_config_entry('session.optimized_model_external_initializers_min_size_in_bytes','1024')
                opts.add_session_config_entry('session.save_external_prepacked_constant_initializers','1')
                actual=path_or_bytes
            elif mode=='external-load':
                assert target.is_file() and (CACHE/(target.name+'.data')).is_file(),target
                actual=str(target)
            else:
                raise ValueError(mode)
            t=time.perf_counter()
            super().__init__(actual,opts,*args,**kwargs)
            info=dict(mode=mode,source=str(path),target=str(target),
                graph_bytes=target.stat().st_size,weights_bytes=(CACHE/(target.name+'.data')).stat().st_size,
                seconds=time.perf_counter()-t)
            print('EXTERNAL_SESSION '+json.dumps(info),flush=True)
            with (OUT/'external-sessions.jsonl').open('a') as f:
                f.write(json.dumps(info)+'\n')
    ort.InferenceSession=Session

def mapped(pid):
    group={}
    name=''
    for line in Path(f'/proc/{pid}/smaps').read_text().splitlines():
        # /proc smaps pathname columns, no invented attribution to the heap.
        if '-' in line.split(':',1)[0] and line.split()[0].count('-')==1:
            fields=line.split(maxsplit=5)
            if len(fields)>4 and len(fields[1])==4:
                name=fields[5] if len(fields)==6 else ''
        elif line.startswith('Pss:') and name.startswith(str(CACHE)) and name.endswith('.data'):
            group[name]=group.get(name,0)+int(line.split()[1])/1024
    return group
old_snap=bench.snap
def snap(pid):
    return {**old_snap(pid),'mapped_derived_mib':sum(mapped(pid).values())}
bench.snap=snap

old_emit=bench.emit
def emit(row):
    row['onnx_mode']=MODE
    old_emit(row)
bench.emit=emit

if __name__=='__main__':
    op=sys.argv[1]
    if op=='alisa-server':
        instrument(MODE)
        bench.alisa_server('baseline',int(sys.argv[3]))
    elif op=='alisa':
        asyncio.run(bench.alisa(MODE,int(sys.argv[3])))
    elif op=='stt':
        instrument(MODE)
        asyncio.run(bench.stt(sys.argv[3]))
    else: raise ValueError(op)
