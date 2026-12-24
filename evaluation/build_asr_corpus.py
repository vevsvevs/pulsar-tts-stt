"""Deterministic short synthesized Russian regression corpus from Pulsar Alisa.

Not a representative human speech benchmark. Used only in CI for comparing
FP32 and INT8 export, never distributed in the production container.
"""

import argparse
import asyncio
import json
from pathlib import Path
import wave

import numpy as np
from wyoming_tts import synthesize, describe


async def build(out):
    out.mkdir(parents=True, exist_ok=False)
    for _ in range(240):
        try:
            info = await describe('127.0.0.1', 10200, timeout=1)
            if info.tts:
                break
        except (OSError, TimeoutError):
            await asyncio.sleep(1)
    else:
        raise TimeoutError('Pulsar stable TTS unavailable')
    rows = []
    for i, text in enumerate(Path(__file__).with_name('gigaam-corpus.txt').read_text(encoding='utf-8').splitlines()):
        result = await synthesize('127.0.0.1', 10200, text, voice='ru_RU-alisa-medium')
        if (result.width, result.channels, result.rate) != (2, 1, 22050):
            raise ValueError('Expected stable Alisa PCM16 mono')
        pcm = np.frombuffer(result.audio, dtype='<i2').astype(np.float32)
        pcm16 = np.interp(np.arange(0, len(pcm), result.rate / 16000), np.arange(len(pcm)), pcm).astype('<i2')
        name = f'{i:02}.wav'
        with wave.open(str(out / name), 'wb') as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16000)
            stream.writeframes(pcm16.tobytes())
        rows.append(dict(wav=name, text=text))
    (out / 'cases.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out', type=Path)
    asyncio.run(build(parser.parse_args().out))
