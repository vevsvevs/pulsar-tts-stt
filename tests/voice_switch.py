"""One real Wyoming endpoint; voice change retains both model workers."""
import asyncio
import json
import math
import sys
from array import array
import urllib.request
from pathlib import Path

from memory import child_pids
from wyoming.client import AsyncTcpClient
from wyoming.tts import Synthesize, SynthesizeVoice, SynthesizeStart, SynthesizeChunk, SynthesizeStop

ALISA = 'ru_RU-alisa-medium'
FEMALE = 'ru_RU-gigaedge-female'
MALE = 'ru_RU-gigaedge-male'

def snapshot():
    with urllib.request.urlopen('http://127.0.0.1:8099/api/status', timeout=5) as r:
        return json.load(r)


def status():
    return next(x for x in snapshot()['components'] if x['name'] == 'tts')


def frontend(data):
    row = next(x for x in data['components'] if x['name'] == 'frontend')
    assert row['pid'] and live(row['pid']), row
    assert row['rss_bytes'] > 0 and row['pss_bytes'] > 0, row
    assert row['idle_seconds'] == 0 and row['unload_in'] is None, row
    return row


def levels(label, audio):
    x = array('h', audio)
    rms = math.sqrt(sum(v*v for v in x)/len(x))
    peak = max(map(abs,x))
    print(label, 'RMS dBFS', round(20*math.log10(rms/32768),1),
          'peak dBFS', round(20*math.log10(peak/32768),1))
    if label != 'Alisa':
        assert 0 < peak <= 27854


def live(pid):
    try:
        # A terminated zombie is no longer consuming resident memory.
        return not any(x.startswith('State:') and '\tZ' in x for x in Path(f'/proc/{pid}/status').read_text().splitlines())
    except FileNotFoundError:
        return False

async def request(c, voice, rate, stream=False):
    selected = SynthesizeVoice(name=voice)
    text = 'Включи свет в доме.'
    if stream:
        await c.write_event(SynthesizeStart(voice=selected).event())
        await c.write_event(SynthesizeChunk(text=text+' ').event())
    else:
        await c.write_event(Synthesize(text=text, voice=selected).event())
    output = bytearray()
    starts = 0
    stopped = not stream
    while True:
        event = await asyncio.wait_for(c.read_event(), 120)
        assert event is not None and event.type != 'error', event
        if event.type in ('audio-start','audio-chunk'):
            assert (event.data['rate'],event.data['width'],event.data['channels']) == (rate,2,1)
        if event.type == 'audio-start':
            starts += 1
        if event.type == 'audio-chunk':
            output.extend(event.payload)
            # Receiving audio before finishing text proves streaming.
            if stream and not stopped:
                await c.write_event(SynthesizeStop().event())
                stopped = True
        if event.type == 'audio-stop':
            break
    if stream:
        assert stopped and (await c.read_event()).type == 'synthesize-stopped'
    assert starts == 1 and len(output) > rate and any(output)
    row = status()
    assert row['pid'] and row['rss_bytes'] > 0 and row['weights_bytes'] > 0
    return row, output

async def main():
    async with AsyncTcpClient('127.0.0.1',10200) as c:
        a, a_audio = await request(c, ALISA, 22050)
        shared = frontend(snapshot())['pid']
        levels("Alisa", a_audio)
        f, f_audio = await request(c, FEMALE, 24000)
        assert frontend(snapshot())['pid'] == shared
        levels('GigaEdge female', f_audio)
        assert f['pid'] != a['pid'] and live(a['pid'])
        native = child_pids(f['pid'])
        assert native
        m, m_audio = await request(c, MALE, 24000, stream=True)
        assert frontend(snapshot())['pid'] == shared
        levels('GigaEdge male', m_audio)
        assert m['pid'] == f['pid'] and native == child_pids(m['pid']) and m_audio != f_audio
        a2, _ = await request(c, ALISA, 22050)
        assert a2['pid'] == a['pid'] and live(m['pid'])
        assert all(map(live,native))
        for voice, rate, pid in [(FEMALE, 24000, f['pid']), (ALISA, 22050, a['pid'])] * 3:
            row, _ = await request(c, voice, rate)
            assert row['pid'] == pid and live(a['pid']) and live(f['pid'])
            assert native == child_pids(f['pid'])
            assert frontend(snapshot())['pid'] == shared
        print('Switched Alisa -> GigaEdge female -> male -> Alisa:', a['pid'],f['pid'],m['pid'],a2['pid'])
        row = frontend(snapshot())
        print('SHARED_FRONTEND_SWITCH_OK', shared, 'PSS', row['pss_bytes'], 'RSS', row['rss_bytes'], flush=True)

async def timed():
    # Real independent 1-minute timers. Repeated cycles check that all worker
    # processes disappear; print cgroup file/anon and working set for diagnosis.
    async def gone(pid, native=()):
        for _ in range(80):
            if not live(pid) and not any(map(live, native)):
                return
            await asyncio.sleep(1)
        raise TimeoutError('Worker or SDK child still alive')
    previous_shared = None
    for cycle in range(2):
        async with AsyncTcpClient('127.0.0.1',10200) as c:
            a, _ = await request(c, ALISA, 22050)
            shared = frontend(snapshot())['pid']
            assert shared != previous_shared, 'frontend must restart after complete unload'
            previous_shared = shared
            shared_native = child_pids(shared)
            assert shared_native, 'mixed profile must use the native text child'
            g, _ = await request(c, FEMALE, 24000)
            assert frontend(snapshot())['pid'] == shared
            native = child_pids(g['pid'])
            assert native and live(a['pid'])
            await asyncio.sleep(30)
            a2, _ = await request(c, ALISA, 22050)
            assert a2['pid'] == a['pid']
            await gone(g['pid'], native)
            assert live(a['pid']), 'GigaEdge timer must not unload Alisa'
            assert frontend(snapshot())['pid'] == shared
            await gone(a['pid'])
            await gone(shared, shared_native)
        data = snapshot()
        tts = next(x for x in data['components'] if x['name'] == 'tts')
        assert all(m['pid'] is None for m in tts['models']), tts
        assert tts['pss_bytes'] == 0 and tts['rss_bytes'] == 0, tts
        row = next(x for x in data['components'] if x['name'] == 'frontend')
        assert row['pid'] is None and row['pss_bytes']==0 and row['rss_bytes']==0, row
        assert data['engines'] == {key: row[key] for key in ('pss_bytes', 'rss_bytes')}, data['engines']
        print('SHARED_FRONTEND_UNLOADED', shared, 'cycle', cycle + 1,
              'PSS', row['pss_bytes'], 'RSS', row['rss_bytes'], flush=True)
        print('After unload cycle', cycle + 1, data['container'], 'gateway', data['gateway'], flush=True)


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(timed() if '--timed' in sys.argv else main(), 600))
