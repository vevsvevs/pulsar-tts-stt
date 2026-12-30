"""Wyoming handle end-to-end using only the isolated SDK virtual fixture."""
import asyncio
import json
import sys
import urllib.request
from pathlib import Path

from gigaedge_models import CACHE
from scene_store import valid
from wyoming.asr import Transcript
from wyoming.client import AsyncTcpClient
from wyoming.event import async_read_event, async_write_event
from wyoming.handle import Handled
from wyoming.info import Describe, Info

async def request(*, satellite=True):
    context = {'conversation_id': 'ci-dialogue'}
    if satellite:
        context['satellite_id'] = 'assist_satellite.bath'
    async with AsyncTcpClient('127.0.0.1', 10200) as c:
        await c.write_event(Describe().event())
        info = Info.from_event(await c.read_event())
        assert len(info.handle) == 1 and info.handle[0].supports_home_control
        assert not info.tts and not info.asr
        await c.write_event(Transcript(text='Включи свет.', language='ru', context=context).event())
        event = await c.read_event()
        assert Handled.is_type(event.type), event
        print(Handled.from_event(event))


def state():
    with urllib.request.urlopen('http://127.0.0.1/test/state', timeout=5) as r:
        return json.load(r)


def status():
    with urllib.request.urlopen('http://127.0.0.1:8099/api/status', timeout=5) as r:
        return next(c for c in json.load(r)['components'] if c['name'] == 'conversation')


async def warmed():
    # Port readiness precedes the asynchronous initial prefill. Wait on its
    # own status, so the idle timeout is not racing the remaining snapshots.
    while True:
        row = status()
        warm = row['warmup']
        assert warm['state'] not in ('partial', 'error'), row
        if warm['state'] == 'complete':
            assert warm['done'] == warm['total'] == 2, row  # one satellite area, both genders
            assert warm['seconds'] is not None and row['scene_bytes'] > 0, row
            assert row['scene_count'] == 2 and row['requests'] == row['failures'] == 0, row
            assert row['scene_saves'] == 2 and row['scene_hits'] == 0, row
            assert len(snapshots()) == 2, 'expected only fresh KV snapshots'
            assert row['state'] == 'unloaded' and not worker_running(), row
            return row
        await asyncio.sleep(.5)


def snapshots():
    files = {}
    for path in (CACHE / 'scenes').glob('*.kv'):
        info = path.lstat()
        assert valid(info), path.name
        files[path.name] = (info.st_ino, info.st_size, info.st_mtime_ns)
    return files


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
    if '--standalone' in sys.argv or '--standalone-restart' in sys.argv:
        initial = await warmed()
        assert not initial['default_room']  # legacy standalone options, satellite still resolves
        if '--standalone-restart' in sys.argv:
            print('KV_REBUILT_AFTER_RESTART', initial['scene_saves'])
            return
        await unauthorized()
        await request()
        assert state()['light_2']['on_off'] and worker_running()
        assert status()['scene_hits'] > initial['scene_hits']
        print('Standalone Wyoming source boundary and direct HA Assist OK')
        return
    # Supervisor exposes the monitor only to Ingress. Observe the actual
    # files and PID in this isolated container instead of bypassing access.
    while len(snapshots()) < 2 or worker_running():
        await asyncio.sleep(.5)
    initial = snapshots()
    assert len(initial) == 2, initial
    assert json.loads(Path('/data/pulsar-settings.json').read_text())['conversation_area_id'] == 'ванная'
    assert state()['light_2']['on_off'] is False
    await request()
    assert state()['light_2']['on_off']
    assert worker_running()
    assert snapshots() == initial
    for _ in range(75):
        if not worker_running():
            break
        await asyncio.sleep(1)
    else:
        raise TimeoutError('Conversation worker not unloaded')
    with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1/test/reset', data=b'{}'), timeout=5) as r:
        assert r.status == 200
    # A phone without a satellite must select the configured default and
    # restore the same on-disk context after the real idle shutdown.
    await request(satellite=False)
    assert state()['light_2']['on_off']
    assert snapshots() == initial
    print('Wyoming native Assist, idle and restart OK')

if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 420))
