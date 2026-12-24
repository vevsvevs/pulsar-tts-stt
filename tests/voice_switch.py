"""One real Wyoming endpoint; voice change must release the old worker."""
import asyncio
import json
import urllib.request
from pathlib import Path

from memory import child_pids
from wyoming.client import AsyncTcpClient
from wyoming.tts import Synthesize, SynthesizeVoice, SynthesizeStart, SynthesizeChunk, SynthesizeStop

ALISA = 'ru_RU-alisa-medium'
FEMALE = 'ru_RU-gigaedge-female'
MALE = 'ru_RU-gigaedge-male'

def status():
    with urllib.request.urlopen('http://127.0.0.1:8099/api/status', timeout=5) as r:
        return next(x for x in json.load(r)['components'] if x['name'] == 'tts')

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
        a, _ = await request(c, ALISA, 22050)
        f, f_audio = await request(c, FEMALE, 24000)
        assert f['pid'] != a['pid'] and not live(a['pid'])
        native = child_pids(f['pid'])
        assert native
        m, m_audio = await request(c, MALE, 24000, stream=True)
        assert m['pid'] == f['pid'] and native == child_pids(m['pid']) and m_audio != f_audio
        a2, _ = await request(c, ALISA, 22050)
        assert a2['pid'] != m['pid'] and not live(m['pid'])
        for _ in range(20):
            if not any(map(live,native)):
                break
            await asyncio.sleep(.1)
        assert not any(map(live,native))
        print('Switched Alisa -> GigaEdge female -> male -> Alisa:', a['pid'],f['pid'],m['pid'],a2['pid'])

if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 360))
