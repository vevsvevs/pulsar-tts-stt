#!/bin/bash
set -euo pipefail
image=$1
state=${2:?use the verified model cache from test-gigaedge.sh}
cid=
trap 'if [[ -n "$cid" ]]; then docker logs "$cid" || true; docker rm -f "$cid" >/dev/null || true; fi' EXIT
# Fetch Small once, then run all three voices with networking disabled.
docker run --rm -v "$state:/data" --entrypoint python "$image" -c 'from ruaccent_models import prepare; prepare()'
matrix_status=0
docker run --init --rm --network none --memory=3g -v "$state:/data" -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_modular_frontend.py || matrix_status=$?
if (( matrix_status != 0 )); then
    echo "::error::12-configuration frontend matrix failed (exit $matrix_status); continuing independent Wyoming checks"
fi
printf '{"tts":true,"stt":false,"conversation":false}\n' > "$state/options.json"
rm -f "$state/pulsar-settings.json"
cid=$(docker run -d --network none --memory=3g -v "$state:/data" "$image")
docker exec -i -e SHORT_PROBE="${SHORT_PROBE:-0}" -e PROBE_48K="${PROBE_48K:-0}" "$cid" python - <<'PY'
import asyncio,json,time,urllib.request,os
from pathlib import Path
from wyoming.client import AsyncTcpClient
from wyoming.info import Describe,Info
from wyoming.tts import Synthesize,SynthesizeVoice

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

async def audio(voice, text='Мы уже дома. Включи свет на 25 процентов.'):
    async with AsyncTcpClient('127.0.0.1',10200) as c:
        await c.write_event(Synthesize(text=text,voice=SynthesizeVoice(name=voice)).event())
        total=0
        nonzero=False
        rate=48000 if resample else (22050 if voice=='ru_RU-alisa-medium' else 24000)
        async with asyncio.timeout(240):
            while True:
                e=await c.read_event()
                assert e is not None and e.type!='error',e
                assert '_pulsar_stats' not in (e.data or {})
                if e.type in ('audio-start','audio-chunk'):
                    assert (e.data['rate'],e.data['width'],e.data['channels']) == (rate,2,1),e.data
                if e.type=='audio-chunk':
                    total+=len(e.payload)
                    nonzero=nonzero or any(e.payload)
                if e.type=='audio-stop': break
        assert total>2000 and nonzero,total
        return total

def pid():
    return next(x['pid'] for x in get('/api/status')['components'] if x['name']=='frontend')

key,view=wait_settings()
from frontend_contract import KEYS, configurations
from settings import MODES
resample=os.getenv('PROBE_48K')=='1'
profiles=list(configurations())
assert len(profiles)==12
for patch in profiles:
    # Test the opt-out and multi-thread setting through the live settings API.
    # The first profile warms on boot; the others must start on first synthesis.
    patch = dict(patch, diagnostics=True, log_tts_text=True, mode=MODES[int(resample)],
                 frontend_threads=2 if patch == profiles[0] else 1,
                 frontend_unload_with_tts=patch != profiles[0])
    if any(view['settings'][k]!=v for k,v in patch.items()):
        view=apply(key,view,patch)
    assert all(view['settings'][k]==v for k,v in patch.items()),view['settings']
    if patch['frontend_unload_with_tts']:
        assert pid() is None
    else:
        for _ in range(120):
            if pid() is not None: break
            time.sleep(.25)
        assert pid() is not None
    a=asyncio.run(audio('ru_RU-alisa-medium'))
    shared=pid()
    assert shared is not None
    b=asyncio.run(audio('ru_RU-gigaedge-female'))
    assert pid()==shared
    c=asyncio.run(audio('ru_RU-gigaedge-male'))
    if os.getenv('SHORT_PROBE')=='1':
        samples=[asyncio.run(audio('ru_RU-gigaedge-male','Свет выключен')) for _ in range(3)]
        print('SHORT_TTS', ''.join(patch[k][0] for k in KEYS), *(round(n/(96000 if resample else 48000), 3) for n in samples))
    assert pid()==shared
    data=get('/api/status')
    row=next(x for x in data['components'] if x['name']=='frontend')
    assert row['pid']==shared and row['rss_bytes']>0 and row['pss_bytes']>0,row
    assert row['idle_seconds']==0 and row['unload_in'] is None,row
    assert row['threads']==patch['frontend_threads'] and row['unload_with_tts']==patch['frontend_unload_with_tts'],row
    print('SHARED_FRONTEND_OK',''.join(patch[k][0] for k in KEYS),a,b,c,shared,'PSS',row['pss_bytes'],'RSS',row['rss_bytes'],flush=True)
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
# One complete trace for each of the 12 language profiles and 3 voices.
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
blocks = [block for block in blocks if any(row.startswith('Вход "Мы уже дома.') for row in block)]
assert len(blocks) == 36, len(blocks)
for i, block in enumerate(blocks,1):
    for key in ('В TTS "', 'Первый звук ', 'Латиница ', 'Ударения ', 'От отправки до PCM'):
        assert sum(row.startswith(key) for row in block) == 1, (i, key, block)
print('DIAGNOSTICS_MATRIX_OK',len(blocks))
PY
exit "$matrix_status"
