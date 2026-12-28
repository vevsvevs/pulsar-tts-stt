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
from wyoming.event import async_read_event, async_write_event
from wyoming.handle import Handled
from wyoming.info import Describe, Info

async def request():
    async with AsyncTcpClient('127.0.0.1', 10200) as c:
        await c.write_event(Describe().event())
        info = Info.from_event(await c.read_event())
        assert len(info.handle) == 1 and info.handle[0].supports_home_control
        assert not info.tts and not info.asr
        await c.write_event(Transcript(text='Включи свет.', language='ru',
                                       context={'conversation_id': 'ci-dialogue', 'satellite_id': 'assist_satellite.bath'}).event())
        event = await c.read_event()
        assert Handled.is_type(event.type), event
        print(Handled.from_event(event))


def state():
    with urllib.request.urlopen('http://127.0.0.1/test/state', timeout=5) as r:
        return json.load(r)


def worker_running():
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args = path.read_bytes().split(b'\0')
            if args[0].endswith(b'/pulsar-gigaedge-conversation'):
                return True
        except OSError:
            pass
    return False


async def unauthorized():
    r, w = await asyncio.open_connection('127.0.0.1', 10200, local_addr=('127.0.0.2', 0))
    try:
        await async_write_event(Describe().event(), w)
        info = Info.from_event(await async_read_event(r))
        assert not info.handle
        await async_write_event(Transcript(text='Включи свет.', language='ru').event(), w)
        event = await async_read_event(r)
        assert event.type == 'error' and event.data['code'] == 'conversation_forbidden', event
        # A concurrent startup prefill may be running. It never authorizes tools.
        assert not state()['light_2']['on_off']
    finally:
        w.close()
        await w.wait_closed()


async def main():
    if '--standalone' in sys.argv:
        await unauthorized()
        await request()
        assert state()['light_2']['on_off'] and worker_running()
        print('Standalone Wyoming source boundary and direct HA Assist OK')
        return
    assert state()['light_2']['on_off'] is False
    await request()
    assert state()['light_2']['on_off']
    assert worker_running()
    for _ in range(75):
        if not worker_running():
            break
        await asyncio.sleep(1)
    else:
        raise TimeoutError('Conversation worker not unloaded')
    with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1/test/reset', data=b'{}'), timeout=5) as r:
        assert r.status == 200
    await request()
    assert state()['light_2']['on_off']
    print('Wyoming native Assist, idle and restart OK')

if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 420))
