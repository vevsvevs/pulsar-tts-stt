"""Offline gate in the release container. Fast timers exercise the real expiry path."""
import asyncio
import os
from pathlib import Path
import tempfile

import gigaam
import live
from memory import child_pids
from model_ready import ready_path
import monitor
import settings
from stt import read_pcm
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioStart, AudioChunk, AudioStop
from wyoming.client import AsyncTcpClient
from wyoming.tts import Synthesize, SynthesizeVoice

ALISA = 'ru_RU-alisa-medium'
EDGE = 'ru_RU-gigaedge-male'


async def until(check):
    async with asyncio.timeout(45):
        while not check():
            await asyncio.sleep(.025)


async def expire(worker):
    await until(lambda: not worker.active)
    worker.set_idle(.12)
    await until(lambda: worker.status()['state'] == 'unloaded')
    worker.set_idle(60)
    assert worker.timer is None and not worker.model_measured


async def synth(port, voice):
    async with AsyncTcpClient('127.0.0.1', port) as client:
        await client.write_event(Synthesize(text='Выключи свет.', voice=SynthesizeVoice(name=voice)).event())
        data = bytearray()
        while True:
            event = await client.read_event()
            assert event and event.type != 'error', event
            if event.type == 'audio-chunk':
                assert event.data['rate'] == 48000
                data.extend(event.payload)
            if event.type == 'audio-stop':
                break
        assert len(data) > 16000 and any(data)


def pids(worker):
    assert worker.pid
    return (worker.pid, *child_pids(worker.pid))


async def startup_retention(service, label):
    """Boot probes release weights immediately, keeping the opted-in processes."""
    cfg = dict(settings.DEFAULTS, tts_idle=1, tts_keep_processes=True, stt=True,
               stt_model=label, stt_idle=1, stt_keep_processes=True)
    settings.save(cfg)
    await service.switch(cfg, ({}, None), startup=True)
    await asyncio.gather(service.stt_warmup, service.tts_warmup)
    workers = service.gateway.workers
    text = workers['frontend']
    voices = workers['tts'].workers
    await until(lambda: text.suspended)
    retained = (workers['stt'], voices['Alisa'], text)
    assert all(w.pid and w.suspended for w in retained)
    assert text.shared and child_pids(text.pid) and not voices['GigaEdge'].pid
    for worker in (*retained, voices['GigaEdge']):
        status = worker.status()
        assert status['startup_seconds'] is not None, status
        assert status['state'] == 'unloaded' and status['unload_in'] is None, status
        assert status['requests'] == status['failures'] == 0, status
    await service.switch(dict(cfg, tts=False, stt=False), ({}, None))
    assert not any(w.pid for w in retained)
    print('RETAIN_STARTUP_OK', flush=True)


async def speech(service, port, profile):
    workers = service.gateway.workers
    router = workers['tts']
    text = workers['frontend']
    alisa, edge = router.workers['Alisa'], router.workers['GigaEdge']
    # Switching profiles can retain the standalone voice across settings.
    assert not alisa.pid and not text.pid
    history = None
    for i in range(3):
        if i:
            # Early preparation must also work if the model's PID is unchanged.
            await router.prefetch(ALISA)
            assert alisa.model_measured and text.resident
        await synth(port, ALISA)
        await synth(port, EDGE)
        await until(lambda: not edge.active and not alisa.active)
        ids = (pids(alisa), pids(text), pids(edge))
        assert len(ids[2]) == 2, ids
        assert (ids[1] == ids[2]) == text.shared
        assert not history or history == ids, (history, ids)
        history = ids
        if i % 2:
            await expire(alisa)
            if text.shared:
                assert text.resident and edge.resident
            await expire(edge)
        else:
            await expire(edge)
            assert text.resident and alisa.resident
            await expire(alisa)
        await until(lambda: text.suspended)
        assert not ready_path(alisa.socket).exists()
        assert pids(alisa) == ids[0] and pids(text) == ids[1]
        if text.shared:
            assert not edge.pid and not text.status()['consumers']
        else:
            assert pids(edge) == ids[2]
        snapshot = monitor.snapshot(workers)
        tts = snapshot['components'][0]
        assert tts['state'] == 'unloaded'
        cards = tts['models']
        assert all(m['state']=='unloaded' and m['unload_in'] is None for m in cards)
        pss = sum(m.get('display',{}).get('pss_bytes',m['pss_bytes']) for m in cards)
        assert pss > 0 and snapshot['engines']['pss_bytes'] == pss
        print('RETAIN_TTS_OK',profile,i,ids,pss//1024,flush=True)
    await service.switch(dict(service.config,tts_keep_processes=False),({},None))
    assert not any(w.pid for w in (alisa,text,edge))


async def recognition(service, port):
    worker = service.gateway.workers['stt']
    assert worker.keep_process and not worker.pid
    pcm = read_pcm(Path('/samples/lite-0.wav'))
    pid = None
    for i in range(3):
        if i == 1:
            await worker.preload_stt()
            assert worker.model_measured
        async with AsyncTcpClient('127.0.0.1', port) as client:
            for request in (Transcribe(language='ru'), AudioStart(16000,2,1),
                            AudioChunk(16000,2,1,pcm), AudioStop()):
                await client.write_event(request.event())
            event = await client.read_event()
            assert event and event.type=='transcript',event
            text = Transcript.from_event(event).text.lower()
            assert 'дом' in text and 'двер' in text, text
        await until(lambda: worker.active == 0)
        assert not pid or pid == worker.pid
        pid = worker.pid
        assert worker.model_measured and worker.last_load > 0
        active = monitor.snapshot(service.gateway.workers)['engines']['pss_bytes']
        await expire(worker)
        assert worker.pid == pid and not ready_path(worker.socket).exists()
        snap = monitor.snapshot(service.gateway.workers)
        retained = snap['engines']['pss_bytes']
        assert 0 < retained < active
        assert worker.requests == i+1
        print('RETAIN_STT_OK', i,pid,active//1024,retained//1024,flush=True)
    await service.switch(dict(service.config, stt=False),({},None))
    assert not worker.pid


async def main():
    assert not settings.CONFIG.exists(), 'requires disposable /data'
    with tempfile.TemporaryDirectory() as work:
        service = live.Runtime(work,None)
        server = await asyncio.start_server(service.gateway.handle,'127.0.0.1',0)
        async with server:
            try:
                port = server.sockets[0].getsockname()[1]
                label = os.environ['CHECK_MODEL']
                assert (gigaam.CACHE / gigaam.MODELS[label]).is_dir()
                await startup_retention(service, label)
                for profile in settings.FRONTEND_PROFILES:
                    cfg = dict(settings.DEFAULTS,tts_idle=1,tts_keep_processes=True,frontend_profile=profile,
                               threads=2,frontend_threads=1,mode=settings.MODES[1])
                    await service.switch(cfg,({},None))
                    await speech(service,port,profile)
                await service.switch(dict(service.config,tts=False,stt=True,stt_model=label,
                                          stt_idle=1,stt_keep_processes=True),({},None))
                await recognition(service,port)
            finally:
                await service.close()


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(),timeout=300))
