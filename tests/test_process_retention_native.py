"""Offline gate in the release container. Fast timers exercise the real expiry path."""
import asyncio
import os
import sys
from pathlib import Path
import tempfile

import gigaam
import live
from memory import child_pids, process_index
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
    await until(lambda: not worker.stopping and worker.status()['state'] == 'unloaded')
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


def running():
    # Include native children reparented to init in this isolated PID namespace.
    return {pid for children in process_index().values() for pid in children}


async def check_processes_stopped(before):
    for _ in range(100):
        remaining = running() - before
        if not remaining:
            break
        await asyncio.sleep(.05)
    assert not remaining, ('startup left child processes', remaining)


async def startup_retention(service, label, tts):
    """Only user requests can start the retention cycle, never a boot probe."""
    before = running()
    cfg = dict(settings.DEFAULTS, threads=2, mode=settings.MODES[1],
               tts=tts, tts_idle=1, tts_keep_processes=True,
               stt=bool(label), stt_model=label or gigaam.DEFAULT,
               stt_idle=1, stt_keep_processes=True, stt_prepack=True)
    settings.save(cfg)
    await service.switch(cfg, ({}, None), startup=True)
    assert service.stt_warmup is None
    workers = service.gateway.workers
    probes = []
    if label:
        probes.append(workers['stt'])
    else:
        assert 'stt' not in workers
    if tts:
        await service.tts_warmup
        text = workers['frontend']
        assert text.shared and not text.status()['consumers']
        probes.extend([*workers['tts'].workers.values(), text])
    else:
        assert service.tts_warmup is None and set(workers) == {'stt'}
    for worker in probes:
        status = worker.status()
        assert worker.keep_process and not worker.suspended and status['pid'] is None, status
        assert (status['startup_seconds'] is None) == (worker.name == 'stt'), status
        assert status['state'] == 'unloaded' and status['unload_in'] is None, status
        assert status['requests'] == status['failures'] == 0, status
    assert monitor.snapshot(workers)['engines'] == {'pss_bytes': 0, 'rss_bytes': 0}
    await check_processes_stopped(before)
    print('STARTUP_PROCESSES_STOPPED', label or 'TTS', 'worker RSS/PSS = 0', flush=True)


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


async def transcribe(port, pcm):
    async with AsyncTcpClient('127.0.0.1', port) as client:
        for request in (Transcribe(language='ru'), AudioStart(16000,2,1),
                        AudioChunk(16000,2,1,pcm), AudioStop()):
            await client.write_event(request.event())
        event = await client.read_event()
        assert event and event.type=='transcript',event
        text = Transcript.from_event(event).text.lower()
        assert 'дом' in text and 'двер' in text, text


async def recognition(service, port):
    worker = service.gateway.workers['stt']
    assert worker.keep_process and not worker.pid
    pcm = read_pcm(Path('/samples/lite-0.wav'))
    pid = None
    for i in range(3):
        if i == 1:
            await worker.preload_stt()
            assert worker.model_measured
        await transcribe(port, pcm)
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
    # Turn retention off, then verify the same expiry path stops the PID.
    await service.switch(dict(service.config, stt_keep_processes=False), ({}, None))
    assert not worker.pid
    await transcribe(port, pcm)
    await until(lambda: not worker.active)
    assert worker.model_loaded and not worker.keep_process
    await expire(worker)
    assert not worker.pid and not ready_path(worker.socket).exists()
    print('STT_IDLE_EXIT_OK', flush=True)


async def timer_transition(service):
    # The saved packing preference takes effect only at zero.
    timed = service.gateway.workers['stt']
    await service.switch(dict(service.config, stt_idle=0), ({}, None))
    await service.stt_warmup
    worker = service.gateway.workers['stt']
    assert timed.closing and worker is not timed
    assert worker.model_loaded and worker.last_load > 0 and not worker.requests
    assert worker.timer is None and not worker.suspended
    await service.switch(dict(service.config, stt_idle=1), ({}, None))
    assert not worker.pid and worker.closing
    assert not service.gateway.workers['stt'].pid and service.stt_warmup is None
    assert settings.load()['stt_prepack']
    print('STT_PREPACK_TIMER_OK', worker.label, flush=True)


async def main():
    assert not settings.CONFIG.exists(), 'requires disposable /data'
    with tempfile.TemporaryDirectory() as work:
        service = live.Runtime(work,None)
        server = await asyncio.start_server(service.gateway.handle,'127.0.0.1',0)
        async with server:
            try:
                port = server.sockets[0].getsockname()[1]
                tts = '--stt-only' not in sys.argv
                label = None if '--tts-only' in sys.argv else os.environ['CHECK_MODEL']
                if label:
                    assert (gigaam.CACHE / gigaam.MODELS[label]).is_dir()
                await startup_retention(service, label, tts)
                if label:
                    if '--check-stt-timer' not in sys.argv:
                        await recognition(service, port)
                    await timer_transition(service)
                    await service.switch(dict(service.config, stt=False), ({}, None))
                if not tts or '--check-stt-timer' in sys.argv:
                    return
                # Exercise the original workers directly, without turning
                # retention off and back on between startup and first use.
                for profile in settings.FRONTEND_PROFILES:
                    if profile != service.config['frontend_profile']:
                        cfg = dict(service.config, tts_keep_processes=True, frontend_profile=profile)
                        await service.switch(cfg, ({}, None))
                    await speech(service,port,profile)
            finally:
                await service.close()


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(),timeout=300))
