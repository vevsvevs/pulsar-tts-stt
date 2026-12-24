"""Private Unix-socket workers. Keep inference imports out of the gateway."""

import asyncio
import os
import sys
from pathlib import Path


def tts(socket, _):
    import output_mode
    import run
    import settings

    cfg = settings.load()
    threads = run.threads(Path('/data/options.json'), os.environ)
    output_mode.activate(cfg.get('mode', output_mode.ORIGINAL), threads)
    run.main(uri='unix://' + socket)


async def stt(socket, argv):
    from recognition import Engine, with_stt
    from settings import load
    from wyoming.server import AsyncEventHandler, AsyncServer

    label, folder, count = argv
    cfg = load()
    engine = Engine(label, Path(folder), int(count), 0, cfg.get('stt_replacements', []))

    class Base(AsyncEventHandler):
        async def handle_event(self, event):
            return False

    await AsyncServer.from_uri('unix://' + socket).run(with_stt(Base, engine))


if __name__ == '__main__':
    kind, socket, *args = sys.argv[1:]
    if kind == 'tts':
        tts(socket, args)
    elif kind == 'stt':
        asyncio.run(stt(socket, args))
    else:
        sys.exit('Unknown model worker')
