"""Offline diagnostics with synthetic text only. Never save a waveform."""
import asyncio
import os
import time
from pathlib import Path
import numpy as np
from wyoming.tts import SynthesizeStart, SynthesizeChunk, SynthesizeStop
from gigaedge_tts import Engine, handler_factory
from gigaedge_models import check, BUNDLED, resources
import resampler


def inspect(frames):
    original = b"".join(frames)
    reference = b"".join(resampler.convert(original, 24000))
    if hasattr(resampler, "Stream24"):
        state = resampler.Stream24()
        rendered = b"".join(p for frame in frames for p in state.push(frame))
        rendered += b"".join(state.push(final=True))
        assert reference == rendered
    else:
        rendered = b"".join(p for frame in frames for p in resampler.convert(frame, 24000))
    assert len(reference) == len(rendered) == 2*len(original)
    diff = np.abs(np.frombuffer(reference, '<i2').astype('i') - np.frombuffer(rendered, '<i2'))
    bounds = np.cumsum([len(f) for f in frames])[:-1]
    near = np.zeros(len(diff), dtype=bool)
    for i in bounds:
        near[max(0, i-112):i+112] = True
    # Look for non-silent *adjacent* repeated fragments of 60-400 ms at
    # 10 ms offsets. Similar sounding syllables need a separate listening test.
    data = np.frombuffer(original, '<i2').astype(np.float64)
    matches = 0
    best = 0.
    for width in range(1440, 9601, 240):
        if len(data) < 2 * width:
            break
        a, b = data[:-width], data[width:]
        def window(arr):
            cs = np.cumsum(np.r_[0., arr])
            return cs[width::240] - cs[:-width:240]
        aa, bb, ab = window(a*a), window(b*b), window(a*b)
        mask = np.minimum(aa,bb) > width * 160**2
        if np.any(mask):
            corr = ab[mask]/np.sqrt(aa[mask]*bb[mask])
            matches += int(np.sum(corr > 0.995))
            best = max(best, float(corr.max()))
    return dict(blocks=len(frames), peak=int(diff.max()), affected=int((diff>0).sum()),
                outside=int((diff[~near]>0).sum()), repeated=matches, corr=round(best,5))


async def main():
    assert check(BUNDLED, resources('tts', acoustic_only=True)[2])
    print("BUNDLED_SHA_OK")
    for threads in (1, 2, 4):
        model = Engine(BUNDLED/'model', threads, 'GigaEdge · женский', prepared=True)
        try:
            await model.bridge.open()
            pid = model.bridge.process.pid
            actual = len(list(Path(f"/proc/{pid}/task").iterdir()))
            print("POOL", threads, actual)
            if os.environ.get("CHECK_VITS_POOL") == "1":
                assert actual == threads, (threads, actual)
            for speaker in [1, 2]:
                if threads == 2 and speaker == 2:
                    # Resume the same acoustic worker before changing speaker.
                    async with asyncio.timeout(90):
                        await model.acoustic_control(5)
                        await model.acoustic_control(6)
                    assert model.bridge.process.pid == pid
                chunks = []
                async def collect(e):
                    chunks.append(e.payload)
                t = time.monotonic()
                await model.pcm("Сегодня на улице двадцать три градуса. Вечером ожидается небольшой дождь, возьмите с собой зонт.".encode(), collect, speaker)
                seconds = time.monotonic() - t
                print("JOIN", threads, speaker, round(seconds, 3), inspect(chunks), flush=True)
            sent = []
            async def emit(e):
                sent.append(e.type)
            handler = handler_factory(model)(None, None)
            handler.write_event = emit
            for event in (SynthesizeStart(), SynthesizeChunk(text="… "),
                          SynthesizeChunk(text="Готово."), SynthesizeStop()):
                if not await handler.handle_event(event.event()):
                    break
            print("PUNCT", threads, "error" in sent, sent.count("audio-chunk"), flush=True)
            if os.environ.get('PATCHED') == '1':
                assert "error" not in sent and "audio-chunk" in sent
        finally:
            await model.bridge.close()


if __name__ == "__main__":
    asyncio.run(main())
