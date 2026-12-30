"""Offline startup on bundled weights and a disposable /data, no live Home Assistant."""
import asyncio
import os
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import live
import model_store
import settings
from voice_switch import graph_files


async def prepare(directory, idle, retain=False):
    cfg = dict(settings.DEFAULTS, tts_model='GigaEdge · мужской', tts_idle=idle,
               tts_keep_processes=retain, conversation=True, conversation_idle=idle,
               conversation_gender='female')
    settings.save(cfg)
    service = live.Runtime(directory, None)
    # The real SDK reads the catalogue through its private HTTP adapter.
    api = Mock(warm_rooms=['Зал'], area_names={'Зал'}, default_room='Зал', default_area='hall')
    api.snapshot.return_value = [dict(id='light.lamp', name='Лампа', area='Зал',
                                      state='off', domain='light', aliases=[], area_aliases=[], attributes={})]
    try:
        with patch('conversation_worker.AssistSession', return_value=api):
            await service.switch(cfg, ({}, None), startup=True)
        workers = service.gateway.workers
        agent = workers['conversation']
        text = workers['frontend']
        voices = workers['tts'].workers
        await asyncio.gather(service.tts_warmup, agent.preload)
        async with asyncio.timeout(15):
            while text.resident:
                await asyncio.sleep(.05)
        for w in (*voices.values(), text, agent):
            row = w.status()
            stays_loaded = w is agent and not idle
            assert row['state'] == ('idle' if stays_loaded else 'unloaded'), row
            assert row['startup_seconds'] is not None, row
            assert row['requests'] == row['failures'] == 0 and row['unload_in'] is None, row
            retained = retain and w in (voices['Alisa'], text)
            assert bool(w.pid) == (stays_loaded or retained), row
        assert agent.warmup_status['state'] == 'complete', agent.status()
        assert len(agent.scenes.sizes) == 1, agent.status()
        assert (agent.saves, agent.hits) == ((1, 0) if idle else (0, 1)), agent.status()
        return graph_files(), agent.scenes.path(agent.plan[0])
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
