"""Actual private engines, model caches, and authorized virtual-house Assist actions.

Run in the built image. Only the agent needs the SDK fixture at /fixture.
Never connect tests to the user's Home Assistant.
"""
import argparse
import asyncio
import hashlib
import math
from array import array
import os

from gigaedge_models import prepare
from gigaedge_native import Bridge

Bridge.diagnostics = True


async def synthesize(folder, label):
    from gigaedge_tts import Engine

    engine = Engine(folder / 'model', 2, label)
    audio = bytearray()

    async def write(event):
        if event.type == 'audio-start':
            assert event.data['rate'] == 24000 and event.data['width'] == 2 and event.data['channels'] == 1
        elif event.type == 'audio-chunk':
            assert event.data['rate'] == 24000
            audio.extend(event.payload)

    try:
        await engine.speak('Проверь, пожалуйста, включён ли свет в доме.'.encode(), write)
        assert 24000 < len(audio) < 24000*2*30 and any(audio)
        samples = array('h', audio)
        peak = max(map(abs, samples))
        rms = math.sqrt(sum(x*x for x in samples)/len(samples))
        assert 0 < peak <= 27854, peak
        print(label, len(audio), hashlib.sha256(audio).hexdigest(),
              'peak dBFS', round(20*math.log10(peak/32768),1),
              'RMS dBFS', round(20*math.log10(rms/32768),1))
        return bytes(audio)
    finally:
        await engine.bridge.close()


async def conversation(folder):
    from gigaedge_conversation import Backend
    from virtual_ha import VirtualAPI
    api = VirtualAPI()
    virtual = api.house
    backend = Backend(folder, 2, api=api)
    try:
        assert virtual.values['light_2']['on_off'] is False
        result = await backend.ask('Включи свет.', {'conversation_id': 'one', 'device_id':'voice-bath'})
        print('virtual house reply', result)
        assert result.handled and virtual.values['light_2']['on_off'] is True
        pid = backend.bridge.process.pid
        result = await backend.ask('Выключи свет в ванной.', {'conversation_id': 'two', 'device_id':'voice-other'})
        assert backend.bridge.process.pid == pid
        print('virtual house reply', result)
        assert result.handled and virtual.values['light_2']['on_off'] is False
        assert virtual.values['light_0']['on_off'] is True and virtual.values['light_1']['on_off'] is True
    finally:
        await backend.close()


async def main(group):
    # The native bridge refuses to run as container PID 1.
    if os.getpid() == 1:
        raise RuntimeError('Run the direct GigaEdge test with docker run --init')
    if group in ('all', 'edge'):
        tts = prepare('tts')
        female = await synthesize(tts, 'GigaEdge · женский')
        male = await synthesize(tts, 'GigaEdge · мужской')
        assert female != male
    if group in ('all', 'agent'):
        await conversation(prepare('function_calling'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('group', nargs='?', choices=('all', 'edge', 'agent'), default='all')
    asyncio.run(asyncio.wait_for(main(parser.parse_args().group), timeout=900))
