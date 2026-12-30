"""Offline startup on bundled weights and a disposable /data, no live Home Assistant."""
import asyncio
import os
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import live
import model_store
import settings
from test_process_retention_native import (ALISA, EDGE, check_processes_stopped, expire,
                                           pids, running, synth, until)
from voice_switch import graph_files


async def after_first_use(service):
    """Keep only real users' processes, including the native shared SDK."""
    server = await asyncio.start_server(service.gateway.handle, '127.0.0.1', 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        text = service.gateway.workers['frontend']
        voices = service.gateway.workers['tts'].workers
        await synth(port, EDGE)
        shared = pids(text)
        await expire(voices['GigaEdge'])
        await until(lambda: text.suspended)
        assert pids(text) == shared and not voices['Alisa'].pid
        await synth(port, ALISA)
        alisa = pids(voices['Alisa'])
        await expire(voices['Alisa'])
        await until(lambda: text.suspended)
        assert pids(text) == shared and pids(voices['Alisa']) == alisa
        assert voices['Alisa'].suspended
        print('RETAIN_AFTER_FIRST_USE_OK', shared, alisa)


async def prepare(directory, idle, retain=False):
    cfg = dict(settings.DEFAULTS, tts_model='GigaEdge · мужской', tts_idle=idle,
               tts_keep_processes=retain, conversation=True, conversation_idle=idle,
               conversation_gender='female', mode=settings.MODES[1])
    settings.save(cfg)
    service = live.Runtime(directory, None)
    # The real SDK reads the catalogue through its private HTTP adapter.
    api = Mock(warm_rooms=['Зал'], area_names={'Зал'}, default_room='Зал', default_area='hall')
    api.snapshot.return_value = [dict(id='light.lamp', name='Лампа', area='Зал',
                                      state='off', domain='light', aliases=[], area_aliases=[], attributes={})]
    before = running()
    try:
        with patch('conversation_worker.AssistSession', return_value=api):
            await service.switch(cfg, ({}, None), startup=True)
        workers = service.gateway.workers
        agent = workers['conversation']
        text = workers['frontend']
        voices = workers['tts'].workers
        await asyncio.gather(service.tts_warmup, agent.preload)
        for w in (*voices.values(), text, agent):
            row = w.status()
            stays_loaded = w is agent and not idle
            assert row['state'] == ('idle' if stays_loaded else 'unloaded'), row
            assert row['startup_seconds'] is not None, row
            assert row['requests'] == row['failures'] == 0 and row['unload_in'] is None, row
            assert bool(w.pid) == stays_loaded and not w.suspended, row
        if idle:
            await check_processes_stopped(before)
            print('NO_WARMUP_PROCESSES_OK', 'keep_processes', retain)
        assert agent.warmup_status['state'] == 'complete', agent.status()
        assert len(agent.scenes.sizes) == 1, agent.status()
        assert (agent.saves, agent.hits) == ((1, 0) if idle else (0, 1)), agent.status()
        graphs = graph_files()
        if retain:
            await after_first_use(service)
            assert graphs == graph_files()
        return graphs, agent.scenes.path(agent.plan[0])
    finally:
        await service.close()


async def main():
    if os.getenv('PULSAR_TEST_DISPOSABLE') != '1' or any(Path('/data').iterdir()):
        raise RuntimeError('Expected empty disposable /data')
    with tempfile.TemporaryDirectory() as root:
        model_store.start_cache_session()
        graphs, snapshot = await prepare(root, 1)
        assert snapshot.is_file()
        # A new set of worker processes in the same app must reuse both caches.
        assert await prepare(root, 0) == (graphs, snapshot)
        model_store.start_cache_session()
        assert not snapshot.exists() and not any(p.exists() for p in graphs)
        new, other = await prepare(root, 1, retain=True)
        assert other != snapshot and other.is_file()
        assert new.keys() == graphs.keys() and all(new[k] != graphs[k] for k in graphs)
        print('NATIVE_SESSION_OK immediate unload, reload, cache reset, retained processes')


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 240))
