#!/bin/bash
set -euo pipefail
image=$1
state=${2:?use the verified model cache from test-gigaedge.sh}
cid=
trap 'if [[ -n "$cid" ]]; then docker logs "$cid" || true; docker rm -f "$cid" >/dev/null || true; fi' EXIT
# Direct adapter test covers all 64 configurations without reloading weights.
docker run --init --rm --network none --memory=3g -v "$state:/data" -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/test_modular_frontend.py
printf '{"tts":true,"stt":false,"conversation":false}\n' > "$state/options.json"
rm -f "$state/pulsar-settings.json"
cid=$(docker run -d --network none --memory=3g -v "$state:/data" "$image")
docker exec -i "$cid" python - <<'PY'
import asyncio,json,time,urllib.request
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

def wait_settings(prior=None):
    for _ in range(300):
        try:
            key=Path('/data/web-admin.token').read_text().strip()
            result=get('/api/settings',key)
            if result['csrf'] != prior:
                assert not result['error'],result['error']
                return key,result
        except (OSError,ValueError): pass
        time.sleep(2)
    raise TimeoutError('settings restart')

async def audio(voice):
    async with AsyncTcpClient('127.0.0.1',10200) as c:
        await c.write_event(Synthesize(text='Мы уже дома. Включи свет на 25 процентов.',voice=SynthesizeVoice(name=voice)).event())
        total=0
        async with asyncio.timeout(240):
            while True:
                e=await c.read_event()
                assert e is not None and e.type!='error',e
                if e.type=='audio-chunk': total+=len(e.payload)
                if e.type=='audio-stop': break
        assert total>2000,total
        return total

def pid():
    return next(x['pid'] for x in get('/api/status')['components'] if x['name']=='frontend')

key,view=wait_settings()
from frontend_contract import KEYS
# Both homogeneous configurations plus each individual switched stage in both
# directions, while using the real settings/restart/voice-switch workflow.
profiles=[dict.fromkeys(KEYS,p) for p in ('pulsar','gigaedge')]
profiles += [dict.fromkeys(KEYS,p)|{key:q} for p,q in (('pulsar','gigaedge'),('gigaedge','pulsar')) for key in KEYS]
for patch in profiles:
    if any(view['settings'][k]!=v for k,v in patch.items()):
        assert get('/api/settings',key,{'settings':patch},view['csrf'])['restart']
        key,view=wait_settings(view['csrf'])
    assert all(view['settings'][k]==v for k,v in patch.items()),view['settings']
    a=asyncio.run(audio('ru_RU-alisa-medium'))
    shared=pid()
    assert shared is not None
    b=asyncio.run(audio('ru_RU-gigaedge-female'))
    assert pid()==shared
    c=asyncio.run(audio('ru_RU-gigaedge-male'))
    assert pid()==shared
    data=get('/api/status')
    row=next(x for x in data['components'] if x['name']=='frontend')
    assert row['rss_bytes'] > 0 and row['idle_seconds']==0
    print('SHARED_FRONTEND_OK',''.join(v[0] for v in patch.values()),a,b,c,shared,'PSS',row['pss_bytes'],'RSS',row['rss_bytes'],flush=True)
assert get('/api/settings',key,{'settings':{'tts':False}},view['csrf'])['restart']
key,view=wait_settings(view['csrf'])
async def describe():
    async with AsyncTcpClient('127.0.0.1',10200) as c:
        await c.write_event(Describe().event())
        info=Info.from_event(await c.read_event())
        assert not info.tts
asyncio.run(describe())
assert not any(x['name']=='frontend' for x in get('/api/status')['components'])
print('WEB_SETTINGS_RESTART_OK',flush=True)
PY
