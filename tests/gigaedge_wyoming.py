"""Integration with the same Wyoming TTS interface Home Assistant uses."""
import asyncio
import json
import os
import urllib.request

from wyoming.client import AsyncTcpClient
from wyoming.info import Describe, Info
from wyoming.tts import Synthesize, SynthesizeVoice

async def main():
    rate = int(os.environ['CHECK_RATE'])
    voice = os.environ['CHECK_VOICE']
    async with AsyncTcpClient('127.0.0.1', 10200) as c:
        await c.write_event(Describe().event())
        info = Info.from_event(await c.read_event())
        assert len(info.tts) == 1 and info.tts[0].voices[0].name == voice
        assert not info.tts[0].supports_synthesize_streaming
        assert not info.handle
        await c.write_event(Synthesize(text='Включи свет в доме.', voice=SynthesizeVoice(name=voice)).event())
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
    with urllib.request.urlopen('http://127.0.0.1:8099/api/status') as r:
        data = json.load(r)
        tts = next(x for x in data['components'] if x['name'] == 'tts')
        assert tts['rss_bytes'] > 0 and tts['label'].startswith('GigaEdge')
        print('GigaEdge Wyoming', voice, rate, len(out), tts)

if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 180))
