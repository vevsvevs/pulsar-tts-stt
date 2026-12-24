"""Actual private engines, model caches, and one authorized virtual-house MCP action.

Run in the built image with the pinned SDK fixture mounted at /fixture.
Never connect tests to the user's Home Assistant.
"""
import asyncio
import hashlib
import os
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from gigaedge_models import prepare
from gigaedge_native import Bridge
from gigaedge_tts import Engine
from gigaedge_conversation import Backend

Bridge.diagnostics = True


async def synthesize(folder, label):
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
        print(label, len(audio), hashlib.sha256(audio).hexdigest())
        return bytes(audio)
    finally:
        await engine.bridge.close()


async def conversation(folder):
    import sys

    sys.path.insert(0, '/fixture')
    import house

    class AuthHandler(house.Handler):
        def do_POST(self):
            if self.headers.get('Authorization') != 'Bearer pulsar-test':
                self.reply(401)
                return
            super().do_POST()

    virtual = house.House(Path('/fixture/houses'), 'lake_house')
    AuthHandler.house = virtual
    srv = ThreadingHTTPServer(('127.0.0.1', 0), AuthHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    backend = Backend(folder, 2, {
        'ha_mcp_url': f'http://127.0.0.1:{srv.server_port}/api/mcp/assist',
        'ha_mcp_token': 'pulsar-test',
        'conversation_room': 'Кухня',
    })
    try:
        assert virtual.values['light_2']['on_off'] is False
        result = await backend.ask('Включи свет в ванной.', {'conversation_id': 'one'})
        print('virtual house reply', result)
        assert result.handled and virtual.values['light_2']['on_off'] is True
        result = await backend.ask('Выключи свет в ванной.', {'conversation_id': 'two'})
        print('virtual house reply', result)
        assert result.handled and virtual.values['light_2']['on_off'] is False
        assert virtual.values['light_0']['on_off'] is True and virtual.values['light_1']['on_off'] is True
    finally:
        await backend.close()
        srv.shutdown()
        srv.server_close()


async def main():
    # Fail before downloading hundreds of MB if the test was accidentally
    # run as container PID 1. The native bridge refuses this for a reason.
    if os.getpid() == 1:
        raise RuntimeError('Run the direct GigaEdge test with docker run --init')
    tts = prepare('tts')
    female = await synthesize(tts, 'GigaEdge · женский')
    male = await synthesize(tts, 'GigaEdge · мужской')
    assert female != male
    await conversation(prepare('function_calling'))


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), timeout=900))
