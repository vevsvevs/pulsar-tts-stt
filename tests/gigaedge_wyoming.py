"""Integration with the same Wyoming TTS interface Home Assistant uses."""
import asyncio
import json
import os
import urllib.request
import wave

from wyoming.client import AsyncTcpClient
from wyoming.info import Describe, Info
from wyoming.tts import Synthesize, SynthesizeVoice, SynthesizeStart, SynthesizeChunk, SynthesizeStop

async def main():
    rate = int(os.environ['CHECK_RATE'])
    voice = os.environ['CHECK_VOICE']
    async with AsyncTcpClient('127.0.0.1', 10200) as c:
        await c.write_event(Describe().event())
        info = Info.from_event(await c.read_event())
        assert len(info.tts) == 1 and {v.name for v in info.tts[0].voices} == {'ru_RU-alisa-medium', 'ru_RU-gigaedge-female', 'ru_RU-gigaedge-male'}
        assert info.tts[0].supports_synthesize_streaming
        assert not info.handle
        await c.write_event(Synthesize(text='Все уже дома. Закрой двери.', voice=SynthesizeVoice(name=voice)).event())
        out = bytearray()
        while True:
            event = await c.read_event()
            assert event is not None and event.type != 'error', event
            if event.type == 'audio-start' or event.type == 'audio-chunk':
                assert event.data['rate'] == rate and event.data['width'] == 2 and event.data['channels'] == 1
            if event.type == 'audio-chunk':
                out.extend(event.payload)
            if event.type == 'audio-stop':
                break
        assert len(out) > rate and any(out)
        with wave.open('/tmp/gigaedge-example.wav', 'wb') as wav:
            wav.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
            wav.writeframes(out)
        # A complete sentence must yield PCM before more text or STOP is sent.
        await c.write_event(SynthesizeStart(voice=SynthesizeVoice(name=voice)).event())
        await c.write_event(SynthesizeChunk(text='Закрой двери. ').event())
        async with asyncio.timeout(60):
            while True:
                event=await c.read_event()
                assert event is not None and event.type not in ('error','audio-stop'),event
                if event.type=='audio-chunk':
                    assert event.payload and event.data['rate']==rate
                    break
        await c.write_event(SynthesizeChunk(text='Мы уже дома.').event())
        await c.write_event(SynthesizeStop().event())
        async with asyncio.timeout(60):
            while True:
                event=await c.read_event()
                assert event is not None and event.type!='error',event
                if event.type=='audio-stop':break
            assert (await c.read_event()).type=='synthesize-stopped'
        print('GIGAEDGE_EARLY_STREAM_OK',voice,rate)
    with urllib.request.urlopen('http://127.0.0.1:8099/api/status') as r:
        data = json.load(r)
        tts = next(x for x in data['components'] if x['name'] == 'tts')
        assert tts['rss_bytes'] > 0 and tts['label'].startswith('GigaEdge')
        assert tts['weights_bytes'] > 0
        print('GigaEdge Wyoming', voice, rate, len(out), tts)

if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 180))
