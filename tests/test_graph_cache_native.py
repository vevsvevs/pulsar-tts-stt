"""Measure bundled CPU voices in a disposable, offline application image.

Run inside the application container with a writable /out. Redirect the
worker's config and graph cache to private test files before the first load.
"""
import asyncio
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
import time

import graph_cache
from memory import child_pids, tree
import settings
from worker import Worker
from wyoming.event import async_read_event, async_write_event
from wyoming.tts import Synthesize

HOOK = """
from pathlib import Path
import graph_cache, settings
root = Path(__file__).parent
settings.CONFIG = root / 'settings.json'
graph_cache.ROOT = root / 'cache'
load = graph_cache.alisa_voice

def measured(cls, original, *args, **kwargs):
    def fallback(*a, **k):
        (root / 'used_stock').touch()
        return original(*a, **k)
    return load(cls, fallback, *args, **kwargs)

graph_cache.alisa_voice = measured

# The shared SDK receives the acoustic directory over its private pipe
# after starting with the original text model. Record the successful
# ATTACH frame, including a stock fallback after a rejected graph.
import sys
if 'GigaEdge' in sys.argv:
    from shared_speech import SharedSDK
    exchange = SharedSDK._exchange
    async def observe(self, op, data=b''):
        result = await exchange(self, op, data)
        if op == 3:
            (root / 'attached').write_bytes(data or bytes(self.source))
        return result
    SharedSDK._exchange = observe
"""


async def synth(worker):
    begin = time.monotonic()
    event = Synthesize(text='На ку́хне сейча́с два́дцать два гра́дуса.').event()
    async with worker.connection() as (reader, writer):
        await async_write_event(event, writer)
        first = None
        samples = 0
        while True:
            audio = await async_read_event(reader)
            assert audio is not None and audio.type != 'error'
            if audio.type == 'audio-chunk':
                assert audio.data['rate'] == 48000
                first = first or time.monotonic()
                samples += len(audio.payload) // 2
            if audio.type == 'audio-stop':
                break
    assert samples > 8000 and first is not None
    return round((first-begin)*1000), round(samples/48)


def assert_native_path(pid, folder, expected):
    children = map(str, child_pids(pid))
    commands = {child: (Path('/proc') / child / 'cmdline').read_bytes().split(b'\0') for child in children}
    (child, args), = [(k,a) for k,a in commands.items() if a[0].endswith(b'pulsar-gigaedge-tts')]
    threads = str(min(2, settings.thread_limit())).encode()
    assert args[1] == b'--shared' and args[3:5] == [threads, threads], args
    print('NATIVE_THREADS requested=2 total_os_threads=', len(list((Path('/proc')/child/'task').iterdir())))
    model = Path((folder.parent.parent / 'attached').read_text())
    text = Path(os.fsdecode(args[2])) / 'text'
    assert text.is_dir() and (model / 'text').samefile(text)
    graph = (model / 'models/decoder.onnx').resolve()
    assert graph.is_file() and graph.is_relative_to(folder) == expected, graph


async def check_standalone_suspend(worker, folder):
    """The native pool survives unload while both sets of ONNX sessions expire."""
    pid = worker.pid
    children = child_pids(pid)
    assert len(children) == 1
    baseline = tree(pid)['pss_bytes']
    for _ in range(2):
        async with asyncio.timeout(90):
            await worker._model_command(False)
            assert worker.pid == pid and child_pids(pid) == children
            idle = tree(pid)['pss_bytes']
            assert 0 < idle < baseline - 32 * 2**20, (baseline, idle)
            await worker._model_command(True)
            await synth(worker)
            assert worker.pid == pid and child_pids(pid) == children
            assert_native_path(pid, folder, True)
            print('GIGAEDGE_STANDALONE_RELOAD', baseline, idle, tree(pid)['pss_bytes'], flush=True)


async def run(root, task, worker, mode, i):
    path = root / 'cache' / task.lower()
    index = path / 'index.json'
    marker = root / 'used_stock'
    marker.unlink(missing_ok=True)
    (root / 'attached').unlink(missing_ok=True)
    enabled = mode != 'bypass'
    os.environ['PULSAR_GRAPH_CACHE'] = '1' if enabled else '0'
    before = index.stat().st_mtime_ns if index.exists() else None
    if mode == 'repair':
        graph = next(path.glob('*.onnx'))
        assert graph.is_file() and not graph.is_symlink() and graph.resolve().is_relative_to(root)
        graph.write_bytes(b'broken graph')
    first, ms = await synth(worker)
    worker.status()
    assert worker.last_load and worker.pid
    if task == 'GigaEdge':
        assert_native_path(worker.pid, path, enabled)
    else:
        assert marker.exists() != enabled, 'Alisa bypassed cached ONNX unexpectedly'
    assert index.is_file()
    state = json.loads(index.read_bytes())
    names = list(state['sha256'])
    assert len(names) == (7 if task == 'GigaEdge' else 1)
    assert graph_cache.valid(path, state['key'], names)
    assert (index.stat().st_mtime_ns == before) == (mode in ('bypass','cached'))
    row = dict(task=task,mode=mode,i=i,load=round(worker.last_load*1000),first=first,ms=ms,
               bytes=sum((path/n).stat().st_size for n in names),pss=tree(worker.pid)['pss_bytes'])
    print('GRAPH_TEST', json.dumps(row,separators=(',',':')), flush=True)
    with Path('/out/graph-test.jsonl').open('a') as f:
        print(json.dumps(row),file=f)
    if task == 'GigaEdge' and mode == 'cached' and i == 0:
        await check_standalone_suspend(worker, path)
    await worker.unload()
    return row


async def main():
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        settings.save(dict(settings.DEFAULTS, threads=2, mode=settings.MODES[1]), path=root/'settings.json')
        (root / 'sitecustomize.py').write_text(HOOK)
        os.environ['PYTHONPATH'] = str(root) + ':' + os.environ['PYTHONPATH']
        for task in ('GigaEdge','Alisa'):
            args = (task,) if task == 'GigaEdge' else (task,'--prepared')
            worker = Worker('tts',task,work,0,args)
            try:
                await run(root,task,worker,'build',0)
                data = []
                # The release gate checks both paths and repair. Keep the
                # longer alternating timings for standalone benchmarking.
                for i in range(1 if '--smoke' in sys.argv else 5):
                    order = ('bypass','cached') if i % 2 == 0 else ('cached','bypass')
                    for mode in order:
                        data.append(await run(root,task,worker,mode,i))
                await run(root,task,worker,'repair',0)
                for mode in ('bypass','cached'):
                    d = [r for r in data if r['mode']==mode]
                    print('GRAPH_MEDIAN',task,mode,median(r['load'] for r in d),median(r['first'] for r in d),flush=True)
            finally:
                await worker.close()


if __name__ == '__main__':
    asyncio.run(main())
