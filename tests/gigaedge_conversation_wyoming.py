"""Wyoming handle end-to-end using only the isolated SDK virtual fixture."""
import asyncio
import json
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from wyoming.asr import Transcript
from wyoming.client import AsyncTcpClient
from wyoming.handle import Handled
from wyoming.info import Describe, Info

sys.path.insert(0, '/fixture')
import house


class AuthHandler(house.Handler):
    def do_POST(self):
        if self.headers.get('Authorization') != 'Bearer pulsar-test':
            self.reply(401)
            return
        super().do_POST()


async def request():
    async with AsyncTcpClient('127.0.0.1', 10200) as c:
        await c.write_event(Describe().event())
        info = Info.from_event(await c.read_event())
        assert len(info.handle) == 1 and info.handle[0].supports_home_control
        assert not info.tts and not info.asr
        await c.write_event(Transcript(text='Включи свет в ванной.', language='ru',
                                       context={'conversation_id': 'ci-dialogue'}).event())
        event = await c.read_event()
        assert Handled.is_type(event.type), event
        print(Handled.from_event(event))


def state():
    with urllib.request.urlopen('http://127.0.0.1:8099/api/status') as r:
        return next(x for x in json.load(r)['components'] if x['name'] == 'conversation')


async def main():
    virtual = house.House(Path('/fixture/houses'), 'lake_house')
    AuthHandler.house = virtual
    srv = ThreadingHTTPServer(('127.0.0.1', 8124), AuthHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert virtual.values['light_2']['on_off'] is False
        await request()
        assert virtual.values['light_2']['on_off']
        assert state()['rss_bytes'] > 0
        for _ in range(75):
            if state()['state'] == 'unloaded':
                break
            await asyncio.sleep(1)
        else:
            raise TimeoutError('Conversation worker not unloaded')
        virtual.reset()
        await request()
        assert virtual.values['light_2']['on_off']
        print('Wyoming conversation, idle and restart OK')
    finally:
        srv.shutdown()
        srv.server_close()

if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 420))
