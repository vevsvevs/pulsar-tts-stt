"""Wyoming client following Home Assistant's 16 kHz PCM protocol."""

import asyncio
import os
import wave
from pathlib import Path

import numpy as np
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncTcpClient
from wyoming.error import Error
from wyoming.info import Describe, Info


def read_pcm(path):
    with wave.open(str(path)) as f:
        assert f.getnchannels() == 1 and f.getsampwidth() == 2
        y = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2")
        return (
            np.interp(np.arange(0, len(y), f.getframerate() / 16000), np.arange(len(y)), y)
            .astype("<i2")
            .tobytes()
        )


async def request(pcm, lang="ru", paced=False):
    async with AsyncTcpClient("127.0.0.1", 10200) as c:
        await c.write_event(Transcribe(language=lang, context={"id": "check"}).event())
        if lang == "ru":
            await c.write_event(AudioStart(rate=16000, width=2, channels=1).event())
            started = asyncio.get_running_loop().time()
            for i in range(0, len(pcm), 3200):
                await c.write_event(
                    AudioChunk(rate=16000, width=2, channels=1, audio=pcm[i : i + 3200]).event()
                )
                if paced:
                    await asyncio.sleep(
                        max(
                            0,
                            started
                            + min(i + 3200, len(pcm)) / 32000
                            - asyncio.get_running_loop().time(),
                        )
                    )
            ended = asyncio.get_running_loop().time()
            await c.write_event(AudioStop().event())
        event = await c.read_event()
        if lang != "ru":
            assert Error.is_type(event.type)
            return
        elapsed = asyncio.get_running_loop().time() - ended
        print(f"PCM={len(pcm) / 32000:.2f} paced={paced} AudioStop->Transcript={elapsed:.3f}s")
        assert Transcript.is_type(event.type), event
        msg = Transcript.from_event(event)
        assert msg.language == "ru" and msg.context == {"id": "check"}
        return msg.text


async def run():
    import sys

    sys.path.insert(0, "/app")
    import gigaam

    async with AsyncTcpClient("127.0.0.1", 10200) as c:
        await c.write_event(Describe().event())
        info = Info.from_event(await c.read_event())
    label = os.environ["CHECK_MODEL"]
    key = gigaam.MODELS[label]
    suffix = " Beta" if os.environ.get("PULSAR_CHANNEL") == "beta" else ""
    assert info.tts[0].name == "Pulsar TTS" + suffix
    assert len(info.asr) == 1 and info.asr[0].name == "Pulsar STT" + suffix, info
    (model,) = info.asr[0].models
    assert model.name == label and model.languages == ["ru"] and model.installed and model.version == key[1]
    # test-stt.sh visits the catalog in order, repeating each generation's
    # last model offline. Wyoming must advertise only the selected variant.
    keys = list(gigaam.MODELS.values())
    expected = set(keys[:keys.index(key) + 1])
    cached = {p.name for p in gigaam.CACHE.iterdir()}
    assert cached == expected, (cached, expected)
    for variant in expected:
        folder = gigaam.CACHE / variant
        assert folder.is_dir() and not folder.is_symlink()
        assert {p.name for p in folder.iterdir()} == set(gigaam.files(variant)), variant
    assert gigaam.valid(gigaam.CACHE / key, key)
    print("STT cache verified", sorted(cached), "selected", key)
    await request(b"", "en")
    pcm = read_pcm(Path("/samples/lite-0.wav"))
    first = await request(pcm, paced=True)
    if os.getenv("CHECK_REPLACEMENTS"):
        assert "ДомФорма" in first and "ДвериФайл" in first, first
    assert await request(bytes(32000)) == ""
    assert first == await request(pcm)
    a, b = await asyncio.gather(request(pcm), request(pcm))
    print(label, a, b)
    assert a == b and "дом" in a.lower() and "двер" in a.lower()
    text = await request(read_pcm(Path("/samples/lite-1.wav")))
    print(label, text)
    assert "мая" in text.lower() or "дожд" in text.lower()
    if key.endswith("_ctc") and "_e2e_" not in key:
        tail = read_pcm(Path("/samples/lite-1.wav"))
        long_text = (await request(pcm + bytes(31 * 32000) + tail)).lower()
        assert "дом" in long_text and ("мая" in long_text or "дожд" in long_text), long_text
    print("STT OK ·", key)


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(run(), timeout=100))
