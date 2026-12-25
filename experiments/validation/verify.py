"""One-off verification of clean candidate, mapping attribution, no real HA."""
import asyncio
from collections import defaultdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from array import array

from bench import PHRASES, snap

OUT = Path('/results')
TAG = sys.argv[2]

def maps(pid):
    # smaps PSS counts real resident mappings proportionally, not binary size.
    # A statically linked bridge totals ALL its own file-backed sections,
    # including non-ORT code: this is only an upper bound on shareable ORT.
    groups = defaultdict(float)
    names = defaultdict(float)
    name = ''
    for line in Path(f'/proc/{pid}/smaps').read_text().splitlines():
        if re.match(r'^[0-9a-f]+-[0-9a-f]+ ', line):
            fields = line.split(maxsplit=5)
            name = fields[5] if len(fields) == 6 else '[anonymous]'
        elif line.startswith('Pss:'):
            val = int(line.split()[1])/1024
            if 'onnxruntime' in name.lower():
                group = 'ort_wheel'
            elif '/pulsar-gigaedge-' in name:
                group = 'native_bridge_all'
            elif name.endswith(('.onnx','.onnx.data','.gguf','.ort')):
                group = 'model_file'
            elif name.startswith('/'):
                group = 'other_file'
            else:
                group = 'anonymous_or_special'
            groups[group] += val
            if name.startswith('/'):
                names[name] += val
    return {'groups_mib': dict(groups), 'largest_mappings': sorted(names.items(),key=lambda x:-x[1])[:12]}

def measure(pid):
    return {**snap(pid), 'maps':maps(pid)}

def report(suite, **fields):
    row = dict(tag=TAG, suite=suite, **fields)
    print('VERIFY '+json.dumps(row,ensure_ascii=False),flush=True)
    (OUT/f'{suite}-{TAG}.json').write_text(json.dumps(row,ensure_ascii=False,indent=2))
    return row

async def tts_request(worker, text):
    from wyoming.event import async_read_event, async_write_event
    from wyoming.tts import Synthesize
    from wyoming.audio import AudioStop, AudioChunk, AudioStart
    async with worker.connection() as (reader,writer):
        start=time.perf_counter()
        await async_write_event(Synthesize(text=text).event(),writer)
        audio=bytearray()
        first=None
        async with asyncio.timeout(90):
            while True:
                ev=await async_read_event(reader)
                assert ev and ev.type!='error',ev
                if AudioStart.is_type(ev.type):
                    assert AudioStart.from_event(ev).rate==22050
                elif AudioChunk.is_type(ev.type):
                    if first is None: first=time.perf_counter()-start
                    audio.extend(ev.payload)
                elif AudioStop.is_type(ev.type): break
    assert audio and any(audio)
    return bytes(audio),first

async def stt_request(worker, pcm):
    from wyoming.event import async_read_event, async_write_event
    from wyoming.asr import Transcribe, Transcript
    from wyoming.audio import AudioStart, AudioChunk, AudioStop
    async with worker.connection() as (r,w):
        t=time.perf_counter()
        for event in (Transcribe(language='ru').event(),AudioStart(rate=16000,width=2,channels=1).event(),
            AudioChunk(rate=16000,width=2,channels=1,audio=pcm).event(),AudioStop().event()):
            await async_write_event(event,w)
        ev=await asyncio.wait_for(async_read_event(r),90)
        assert ev and Transcript.is_type(ev.type),ev
        return Transcript.from_event(ev).text,time.perf_counter()-t

async def python_workers():
    from worker import Worker
    import gigaam
    import numpy as np
    with tempfile.TemporaryDirectory() as work:
        a=Worker('tts','Alisa',work,0)
        key='v3_ctc'
        label=next(k for k,v in gigaam.MODELS.items() if v==key)
        b=Worker('stt',label,work,0,(label,str(Path('/data/bench-stt')/key/key),'2'))
        try:
            if TAG=='candidate':
                assert a.TRIM_DELAY==5 and a.TRIM_INTERVAL==30
            for phrase in PHRASES:
                audio,ttfa=await tts_request(a,phrase)
                if TAG=='baseline' and phrase==PHRASES[4]:
                    x=np.frombuffer(audio,dtype='<i2')
                    pcm=np.interp(np.arange(0,len(x),22050/16000),np.arange(len(x)),x).astype('<i2').tobytes()
                    (OUT/'common.pcm').write_bytes(pcm)
            before=measure(a.pid)
            await asyncio.sleep(7)
            after=measure(a.pid)
            pid=a.pid
            _,next_ttfa=await tts_request(a,PHRASES[4])
            assert a.pid==pid and a.ready
            report('alisa',before=before,after=after,ttfa=next_ttfa)
            # Keep Alisa resident while loading STT to attribute shared library PSS.
            pcm=(OUT/'common.pcm').read_bytes()
            assert pcm
            stt_before=[]
            for _ in range(3): stt_before.append(await stt_request(b,pcm))
            await stt_request(b,pcm*8)
            before=measure(b.pid)
            await asyncio.sleep(7)
            after=measure(b.pid)
            pid=b.pid
            stt_after=[await stt_request(b,pcm) for _ in range(3)]
            assert b.pid==pid and b.ready
            assert [x[0] for x in stt_before]==[x[0] for x in stt_after]
            report('stt',before=before,after=after,turns=stt_before,after_turns=stt_after,alisa_concurrent=measure(a.pid))
            if TAG=='candidate':
                orig=json.loads((OUT/'stt-baseline.json').read_text())
                assert [x[0] for x in orig['turns']]==[x[0] for x in stt_before]
        finally:
            await a.close()
            await b.close()

async def native():
    from gigaedge_native import Bridge
    from gigaedge_conversation import Backend
    from gigaedge_tts import Engine
    from virtual_ha import VirtualAPI
    Bridge.diagnostics=True
    edge=Engine(Path('/data/gigaedge/tts/model'),2,'GigaEdge · женский')
    api=VirtualAPI()
    llm=Backend(Path('/data/gigaedge/function_calling'),2,api=api)
    async def speak(phrase,speaker):
        data=array('h')
        start=time.perf_counter()
        first=None
        async def collect(ev):
            nonlocal first
            if ev.type=='audio-chunk':
                if first is None: first=time.perf_counter()-start
                data.extend(array('h',ev.payload))
        await edge.speak(phrase.encode(),collect,speaker)
        peak=max(map(abs,data))
        assert 0<peak<=27854
        return dict(peak=peak,rms=math.sqrt(sum(x*x for x in data)/len(data)),
                    first_seconds=first,seconds=time.perf_counter()-start)
    async def ask(text,ident,dev):
        t=time.perf_counter()
        r=await llm.ask(text,{'conversation_id':ident,'device_id':dev})
        return dict(reply=r.text,handled=r.handled,follow=r.continue_conversation,seconds=time.perf_counter()-t)
    try:
        await edge.bridge.open()
        tpid=edge.bridge.process.pid
        turns=[await speak(p,s) for s in (1,2) for p in (PHRASES[0],PHRASES[4],PHRASES[10],PHRASES[12])]
        before=measure(tpid)
        await llm.open()
        lpid=llm.bridge.process.pid
        r1=await ask('Включи свет.','one','voice-bath')
        assert r1['handled'] and api.house.values['light_2']['on_off'] is True
        r2=await ask('Выключи свет в ванной.','two','voice-other')
        assert r2['handled'] and api.house.values['light_2']['on_off'] is False
        llm_before=measure(lpid)
        await asyncio.sleep(36)  # maximum 30s cooldown plus margin
        edge_after=measure(tpid)
        llm_after=measure(lpid)
        r3=await ask('Включи свет.','three','voice-bath')
        assert r3['handled'] and api.house.values['light_2']['on_off'] is True
        after_audio=await speak(PHRASES[4],1)
        assert edge.bridge.process.pid==tpid and llm.bridge.process.pid==lpid
        report('edge',before=before,after=edge_after,turns=turns,next=after_audio)
        report('llm',before=llm_before,after=llm_after,turns=[r1,r2,r3])
        if TAG=='candidate':
            orig=json.loads((OUT/'llm-baseline.json').read_text())
            assert [{k:v for k,v in r.items() if k!='seconds'} for r in orig['turns']]==[{k:v for k,v in r.items() if k!='seconds'} for r in (r1,r2,r3)]
            assert llm_before['maps']['groups_mib'].get('model_file',0)>70, llm_before
    finally:
        await edge.bridge.close()
        await llm.close()

asyncio.run(python_workers() if sys.argv[1]=='python' else native())
