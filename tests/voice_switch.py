"""One real Wyoming endpoint; voice change retains both model workers."""
import asyncio
import json
import math
import os
import sys
import time
from array import array
import urllib.request
from pathlib import Path

import graph_cache
from memory import child_pids
from wyoming.client import AsyncTcpClient
from wyoming.tts import Synthesize, SynthesizeVoice, SynthesizeStart, SynthesizeChunk, SynthesizeStop

ALISA = 'ru_RU-alisa-medium'
FEMALE = 'ru_RU-gigaedge-female'
MALE = 'ru_RU-gigaedge-male'

def snapshot():
    with urllib.request.urlopen('http://127.0.0.1:8099/api/status', timeout=5) as r:
        return json.load(r)


def model(data, family):
    tts = next(x for x in data['components'] if x['name'] == 'tts')
    return next(m for m in tts['models'] if m['model_family'] == family)


def frontend(data):
    row = next(x for x in data['components'] if x['name'] == 'frontend')
    assert row['shared'] and row['profile'] == 'gigaedge', row
    assert row['pid'] and live(row['pid']), row
    giga = model(data, 'GigaEdge')
    if giga['pid'] is None:
        assert row['rss_bytes'] > 0 and row['pss_bytes'] > 0, row
        assert row['consumers'] == ['Alisa'], row
    else:
        assert row['pid'] == giga['pid'] and row.get('memory_accounted_in') == 'GigaEdge', row
        assert row['rss_bytes'] is None and row['pss_bytes'] is None, row
        assert giga['rss_bytes'] > 0 and giga['pss_bytes'] > 0, giga
        expected = {'GigaEdge', 'Alisa'} if model(data, 'Alisa')['pid'] else {'GigaEdge'}
        assert set(row['consumers']) == expected, row
    assert row['idle_seconds'] == 0 and row['unload_in'] is None, row
    return row


def graph_files():
    files = {}
    for family, count in (('alisa', 1), ('gigaedge', 7)):
        folder = graph_cache.ROOT / family
        graphs = list(folder.glob('*.onnx'))
        assert len(graphs) == count, (family, graphs)
        for path in [folder / 'index.json', *graphs]:
            info = path.stat()
            assert info.st_size > 0, path
            files[path] = (info.st_ino, info.st_mtime_ns)
    return files


async def startup(timed):
    """Both voices and text must be released after warmup, even with no timer."""
    loaded = {}
    while True:
        data = snapshot()
        voices = [model(data, name) for name in ('Alisa', 'GigaEdge')]
        text = next(x for x in data['components'] if x['name'] == 'frontend')
        rows = [*voices, text]
        for row in rows:
            assert row['requests'] == row['failures'] == 0, row
            if row['startup_seconds'] is not None:
                first_seen = loaded.setdefault(row.get('model_family', 'frontend'), time.monotonic())
                # The shared frontend may still be needed by the second voice.
                if row is not text and row['state'] != 'unloaded':
                    assert time.monotonic() - first_seen < 15, row
        assert all(m['idle_seconds'] == (60 if timed else 0) for m in voices), voices
        if len(loaded) == 3:
            if all(r['state'] == 'unloaded' and r['pid'] is None for r in rows):
                assert not text['consumers'], text
                assert all(r['unload_in'] is None for r in rows), rows
                break
            assert time.monotonic() - max(loaded.values()) < 15, rows
        await asyncio.sleep(.2)
    print('TTS_STARTUP_OK released', len(graph_files()), 'cache files')


async def resident_voices(expected):
    """Check the idle state after the gateway finishes forwarding the last PCM."""
    async with asyncio.timeout(5):
        while True:
            data = snapshot()
            voices = [model(data, name) for name in ('Alisa', 'GigaEdge')]
            if not any(row['active'] for row in voices):
                break
            await asyncio.sleep(.05)
    for row in voices:
        family = row['model_family']
        assert row['idle_seconds'] == 0 and row['unload_in'] is None, row
        if family in expected:
            assert row['state'] == 'idle' and row['pid'] == expected[family], row
            assert row['requests'] > 0 and live(row['pid']), row
        else:
            assert row['state'] == 'unloaded' and row['pid'] is None, row
            assert row['requests'] == 0, row
    return frontend(data)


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
    row = model(snapshot(), 'Alisa' if voice == ALISA else 'GigaEdge')
    assert row['pid'] and row['rss_bytes'] > 0 and row['weights_bytes'] > 0
    return row, output

async def main():
    graphs = graph_files()
    async with AsyncTcpClient('127.0.0.1',10200) as c:
        order = [('Alisa', ALISA, 22050), ('GigaEdge', FEMALE, 24000)]
        if os.environ.get('FIRST_FAMILY') == 'GigaEdge':
            order.reverse()
        both, results = {}, {}
        for family, voice, rate in order:
            row, audio = results[family] = await asyncio.wait_for(request(c, voice, rate), 60)
            both[family] = row['pid']
            pid = (await resident_voices(both))['pid']
            assert graph_files() == graphs, f'first {family} request rebuilt the startup cache'
            if len(both) == 1:
                shared, native = pid, child_pids(pid)
                assert native
                print('ONLY_REQUESTED_VOICE_RESIDENT', family, flush=True)
            else:
                assert pid == shared
            levels('Alisa' if voice == ALISA else 'GigaEdge female', audio)
        a, _ = results['Alisa']
        f, f_audio = results['GigaEdge']
        assert f['pid'] != a['pid'] and live(a['pid'])
        assert shared == f['pid'] and native == child_pids(shared)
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
        assert (await resident_voices(both))['pid'] == shared
        assert graph_files() == graphs, 'switching voices rebuilt the startup cache'
        print('Switched voices, first', order[0][0], a['pid'],f['pid'],m['pid'],a2['pid'])
        row = model(snapshot(), 'GigaEdge')
        print('SHARED_FRONTEND_SWITCH_OK', shared, 'combined PSS', row['pss_bytes'],
              'combined RSS', row['rss_bytes'], flush=True)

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
    graphs = graph_files()
    # Change the order so each family gets to keep the SDK after the other
    # family times out. Both must release it at the end of each cycle.
    for cycle, (first, last) in enumerate(((ALISA, FEMALE), (FEMALE, ALISA))):
        async with AsyncTcpClient('127.0.0.1',10200) as c:
            def rate(voice):
                return 22050 if voice == ALISA else 24000

            early, _ = await request(c, first, rate(first))
            shared = frontend(snapshot())['pid']
            assert shared != previous_shared, 'frontend must restart after complete unload'
            previous_shared = shared
            native = child_pids(shared)
            assert native, 'shared frontend must have a native SDK child'
            late, _ = await request(c, last, rate(last))
            assert frontend(snapshot())['pid'] == shared and child_pids(shared) == native
            await asyncio.sleep(30)
            refreshed, _ = await request(c, last, rate(last))
            assert refreshed['pid'] == late['pid']
            # The GigaEdge process stays alive as long as Alisa needs the SDK.
            # Its idle timeout detaches only the acoustic model in that case.
            for _ in range(50):
                data = snapshot()
                if model(data, early['model_family'])['pid'] is None:
                    break
                await asyncio.sleep(1)
            else:
                raise TimeoutError('First voice failed to expire')
            assert model(data, late['model_family'])['pid'] == late['pid']
            assert frontend(data)['pid'] == shared and child_pids(shared) == native
            # One voice and its text process must account for the entire
            # engine total, regardless of which acoustic worker expired first.
            remaining = model(data, late['model_family'])
            for key in ('pss_bytes', 'rss_bytes'):
                shown = remaining['display'].get(key, remaining[key])
                assert shown == data['engines'][key] > 0, (remaining, data['engines'])
            if first == ALISA:
                await gone(early['pid'])
            else:
                await gone(late['pid'])
            await gone(shared, native)
        data = snapshot()
        tts = next(x for x in data['components'] if x['name'] == 'tts')
        assert all(m['pid'] is None for m in tts['models']), tts
        assert tts['pss_bytes'] == 0 and tts['rss_bytes'] == 0, tts
        row = next(x for x in data['components'] if x['name'] == 'frontend')
        assert row['pid'] is None and row['pss_bytes']==0 and row['rss_bytes']==0, row
        assert data['engines'] == {key: row[key] for key in ('pss_bytes', 'rss_bytes')}, data['engines']
        assert data['gateway']['rss_bytes'] > 0, data['gateway']
        assert all(m['display'].get('pss_bytes', m['pss_bytes']) == 0 for m in tts['models'])
        assert graph_files() == graphs, 'idle reload rebuilt the application graph cache'
        print('SHARED_FRONTEND_UNLOADED', shared, 'cycle', cycle + 1,
              'PSS', row['pss_bytes'], 'RSS', row['rss_bytes'], flush=True)
        print('After unload cycle', cycle + 1, data['container'], 'gateway', data['gateway'], flush=True)


if __name__ == '__main__':
    if '--startup' in sys.argv:
        asyncio.run(asyncio.wait_for(startup('--timed' in sys.argv), 240))
    else:
        asyncio.run(asyncio.wait_for(timed() if '--timed' in sys.argv else main(), 600))
