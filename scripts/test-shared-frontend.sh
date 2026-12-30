#!/bin/bash
set -euo pipefail
image=$1
state=${2:?use the verified model cache from test-gigaedge.sh}
cid=
trap 'if [[ -n "$cid" ]]; then docker logs "$cid" || true; docker rm -f "$cid" >/dev/null || true; fi' EXIT
# Both mitrokun frontends must be usable from the image alone.
matrix_status=0
docker run --init --rm --network none --memory=3g -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_mitrokun_profiles.py || matrix_status=$?
if (( matrix_status != 0 )); then
    echo "::error::Upstream mitrokun comparison failed (exit $matrix_status); continuing independent Wyoming checks"
fi
# Enable TTS live so each profile begins cold, without the boot-only preload.
printf '{"tts":false,"stt":false,"conversation":false}\n' > "$state/options.json"
rm -f "$state/pulsar-settings.json"
cid=$(docker run -d --network none --memory=3g -v "$state:/data" "$image")
docker exec -i -e SHORT_PROBE="${SHORT_PROBE:-0}" -e PROBE_48K="${PROBE_48K:-0}" "$cid" python - <<'PY'
import asyncio,json,time,urllib.request,os
from pathlib import Path
from wyoming.client import AsyncTcpClient
from wyoming.info import Describe,Info
from wyoming.tts import Synthesize,SynthesizeVoice,SynthesizeStart,SynthesizeChunk,SynthesizeStop
from settings import FRONTEND_PROFILES,MODES,thread_limit

ALISA='ru_RU-alisa-medium'
FEMALE='ru_RU-gigaedge-female'
MALE='ru_RU-gigaedge-male'

def get(path, key=None, data=None, csrf=None):
    headers={}
    if key: headers['Authorization']='Bearer '+key
    if data is not None: headers.update({'Content-Type':'application/json','X-Pulsar-CSRF':csrf})
    req=urllib.request.Request('http://127.0.0.1:8099'+path, data=None if data is None else json.dumps(data).encode(),headers=headers)
    return json.load(urllib.request.urlopen(req,timeout=10))

def wait_settings():
    for _ in range(300):
        try:
            key=Path('/data/web-admin.token').read_text().strip()
            result=get('/api/settings',key)
            assert not result['error'],result['error']
            return key,result
        except (OSError,ValueError): pass
        time.sleep(2)
    raise TimeoutError('settings')

def apply(key, view, patch):
    job = get('/api/settings', key, {'settings':patch}, view['csrf'])
    assert job['state']=='checking',job
    for _ in range(600):
        state=get('/api/settings/progress',key)
        assert state['id']==job['id']
        assert state['state'] not in ('review','error'),state
        if state['state']=='done':
            current=get('/api/settings',key)
            assert current['csrf']!=view['csrf']
            assert current['settings']['keep_models']
            return current
        time.sleep(.1)
    raise TimeoutError('live apply')

async def audio(voice, text='Мы уже дома. Включи свет на 25 процентов.', *, stream=False):
    async with AsyncTcpClient('127.0.0.1',10200) as c:
        selected=SynthesizeVoice(name=voice)
        if stream:
            await c.write_event(SynthesizeStart(voice=selected).event())
            first=('В детской 18.', '5 градусов. ')
            last=('Сейчас 02:', '57')
            for part in first:
                await c.write_event(SynthesizeChunk(text=part).event())
        else:
            await c.write_event(Synthesize(text=text,voice=selected).event())
        total=0
        starts=0
        nonzero=False
        stopped=not stream
        rate=48000 if resample else (22050 if voice==ALISA else 24000)
        async with asyncio.timeout(240):
            while True:
                e=await c.read_event()
                assert e is not None and e.type!='error',e
                assert '_pulsar_stats' not in (e.data or {})
                if e.type in ('audio-start','audio-chunk'):
                    assert (e.data['rate'],e.data['width'],e.data['channels']) == (rate,2,1),e.data
                if e.type=='audio-start':
                    starts+=1
                if e.type=='audio-chunk':
                    assert starts==1 and e.payload
                    total+=len(e.payload)
                    nonzero=nonzero or any(e.payload)
                    if not stopped:
                        # Prove a complete sentence reaches the client without
                        # waiting for the rest of the text or SynthesizeStop.
                        for part in last:
                            await c.write_event(SynthesizeChunk(text=part).event())
                        # HA also sends a compatibility copy. It must not be read twice.
                        await c.write_event(Synthesize(text=''.join(first+last),voice=selected).event())
                        await c.write_event(SynthesizeStop().event())
                        stopped=True
                if e.type=='audio-stop': break
            if stream:
                assert stopped and (await c.read_event()).type=='synthesize-stopped'
        assert starts==1 and total>2000 and nonzero,total
        return total

def component(name):
    return next(x for x in get('/api/status')['components'] if x['name']==name)

def pid():
    return component('frontend')['pid']

def voice_pid(family):
    return next(x['pid'] for x in component('tts')['models'] if x['model_family']==family)

def check_cards(shared):
    snapshot=get('/api/status')
    rows={x['name']:x for x in snapshot['components']}
    text=rows['frontend']
    voices={x['model_family']:x for x in rows['tts']['models']}
    alisa,giga=voices['Alisa'],voices['GigaEdge']
    assert text['weights_bytes']>0 and all(v['weights_bytes']>0 for v in voices.values())
    assert alisa['display']['weights_bytes']==alisa['weights_bytes']+text['weights_bytes']
    if shared:
        assert giga['display']['weights_bytes']==giga['weights_bytes']+text['weights_bytes']
    for metric in ('pss_bytes','rss_bytes'):
        # With both voices active, the shared process is already charged to
        # GigaEdge. A separate Mitrokun process belongs only to Alisa.
        extra=0 if shared else text[metric]
        assert alisa['display'].get(metric,alisa[metric])==alisa[metric]+extra
        assert rows['tts'][metric]==alisa[metric]+giga[metric]
        assert snapshot['engines'][metric]==rows['tts'][metric]+extra

key,view=wait_settings()
resample=os.getenv('PROBE_48K')=='1'
assert set(FRONTEND_PROFILES)=={'gigaedge','ruaccent','silero'}
assert view['settings']['frontend_profile']=='gigaedge'
assert view['settings']['tts_idle']==0
assert 'frontend_unload_with_tts' not in view['settings']
previous_alisa=None
for profile in FRONTEND_PROFILES:
    patch = dict(tts=True, frontend_profile=profile, diagnostics=True, log_tts_text=True, mode=MODES[int(resample)],
                 frontend_threads=min(2,thread_limit()) if profile=='ruaccent' else 1)
    if any(view['settings'][k]!=v for k,v in patch.items()):
        view=apply(key,view,patch)
    assert all(view['settings'][k]==v for k,v in patch.items()),view['settings']
    shared_sdk = profile=='gigaedge'
    row=component('frontend')
    assert row['profile']==profile and row['shared']==shared_sdk,row
    assert row['pid'] is None and not row['consumers'],row
    b=asyncio.run(audio(FEMALE))
    giga=voice_pid('GigaEdge')
    assert giga is not None
    row=component('frontend')
    if shared_sdk:
        assert row['pid']==giga and row['consumers']==['GigaEdge'],row
    else:
        assert row['pid'] is None and not row['consumers'],row
    a=asyncio.run(audio(ALISA))
    alisa=voice_pid('Alisa')
    assert alisa and alisa!=previous_alisa, 'Alisa dictionary was not reset'
    previous_alisa=alisa
    shared=pid()
    assert shared and shared!=alisa
    assert (shared==giga)==shared_sdk
    c=asyncio.run(audio(MALE))
    streamed=[asyncio.run(audio(voice,stream=True)) for voice in (ALISA,FEMALE,MALE)]
    assert voice_pid('GigaEdge')==giga and voice_pid('Alisa')==alisa
    print('PROFILE_STREAM_OK', profile, *streamed, flush=True)
    if os.getenv('SHORT_PROBE')=='1':
        samples=[asyncio.run(audio(MALE,'Свет выключен')) for _ in range(3)]
        print('SHORT_TTS', profile, *(round(n/(96000 if resample else 48000), 3) for n in samples))
    row=component('frontend')
    assert row['pid']==shared and row['threads']==patch['frontend_threads'],row
    assert row['idle_seconds']==0 and row['unload_in'] is None,row
    assert 'unload_with_tts' not in row,row
    if shared_sdk:
        assert set(row['consumers'])=={'Alisa','GigaEdge'},row
        assert row.get('memory_accounted_in')=='GigaEdge',row
        assert row['rss_bytes'] is None and row['pss_bytes'] is None,row
        metrics=next(x for x in component('tts')['models'] if x['model_family']=='GigaEdge')
    else:
        assert row['consumers']==['Alisa'],row
        assert 'memory_accounted_in' not in row,row
        metrics=row
    assert metrics['rss_bytes']>0 and metrics['pss_bytes']>0,metrics
    check_cards(shared_sdk)
    print('SHARED_FRONTEND_OK',profile,a,b,c,shared,'PSS',metrics['pss_bytes'],'RSS',metrics['rss_bytes'],flush=True)
async def describe():
    async with AsyncTcpClient('127.0.0.1',10200) as c:
        await c.write_event(Describe().event())
        assert Info.from_event(await c.read_event()).tts
        same=apply(key,view,{'tts_idle':2, 'log_tts_text':False})
        assert pid()==shared
        apply(key,same,{'tts':False})
        await c.write_event(Describe().event())
        info=Info.from_event(await c.read_event())
        assert not info.tts
asyncio.run(describe())
assert not any(x['name']=='frontend' for x in get('/api/status')['components'])
print('WEB_SETTINGS_LIVE_OK',flush=True)
PY
# Runtime library warnings use stderr and can interleave with split stdout records.
docker logs "$cid" > "$state/diag-matrix.log" 2> "$state/diag-matrix.stderr"
# One full and one streaming trace for each of the 3 profiles and 3 voices.
python3 - "$state/diag-matrix.log" <<'PY'
import sys
from pathlib import Path
lines = Path(sys.argv[1]).read_text().splitlines()
blocks = []
for line in lines:
    if line.startswith('[TTS #'):
        blocks.append([])
    elif line.startswith('  ') and blocks:
        blocks[-1].append(line.strip())
    elif line.startswith('[') and blocks:
        blocks.append([])
full = [b for b in blocks if any(row.startswith('Вход "Мы уже дома.') for row in b)]
stream = [b for b in blocks if any(row.startswith('Вход 1 ') for row in b)]
assert len(full) == len(stream) == 9, (len(full),len(stream))
for group in (full, stream):
    profiles = [line for block in group for line in block if line.startswith('Профиль ')]
    # All six GigaEdge requests use the SDK. Alisa uses each profile once.
    assert profiles.count('Профиль  GigaEdge SDK') == 7, profiles
    assert profiles.count('Профиль  Mitrokun · RUAccent') == 1, profiles
    assert profiles.count('Профиль  Mitrokun · Silero') == 1, profiles
for i, block in enumerate(full + stream,1):
    for key in ('Первый звук, всего  ', 'До начала синтеза после отправки  ',
                'Синтез до первого PCM  '):
        assert sum(row.startswith(key) for row in block) == 1, (i, key, block)
for block in stream:
    inputs = [row.split('"',2)[1].strip() for row in block if row.startswith('Вход ')]
    assert inputs == ['В детской 18.5 градусов.', 'Сейчас 02:57'], block
print('DIAGNOSTICS_MATRIX_OK',len(full),len(stream))
PY
exit "$matrix_status"
