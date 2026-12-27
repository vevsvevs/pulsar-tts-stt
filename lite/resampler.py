"""22.05 or 24 kHz PCM16 mono to 48 kHz with bounded temporary buffers."""

from functools import lru_cache
from math import gcd

import numpy as np

RADIUS = 56
OUT = 4800


@lru_cache(maxsize=2)
def kernels(rate=22050):
    # 320 phases for the reduced 48000/22050 ratio. Match the HQ1 A/B control.
    divisor = gcd(rate, 48000)
    up, down = 48000 // divisor, rate // divisor
    phase = (np.arange(up) * down % up) / up
    t = np.arange(-RADIUS, RADIUS + 1) - phase[:, None]
    k = np.sinc(t * 0.966) * np.kaiser(2 * RADIUS + 1, 9)
    return (k / k.sum(axis=1, keepdims=True)).astype(np.float32)


class Stream24:
    """One continuous 24 kHz utterance, split into 100 ms output blocks.

    A symmetric FIR needs samples on both sides. Retain the left wing
    and delay the right wing by 56 input samples (2.33 ms). Only the
    two actual ends of the utterance have zero padding.
    """
    def __init__(self):
        self.tail = bytes(2 * RADIUS)
        self.bank = kernels(24000)

    def push(self, pcm=b"", *, final=False):
        if len(pcm) % 2:
            raise ValueError("Partial PCM16 sample")
        data = self.tail + pcm
        source = np.frombuffer(data, dtype="<i2")
        block = OUT // 2
        pos = 0
        while True:
            left = len(source) - pos - RADIUS
            if left <= 0 or (not final and left < block + RADIUS):
                break
            count = min(left, block)
            section = source[pos:pos + count + 2 * RADIUS]
            pos += count
            if not np.any(section):
                yield bytes(4 * count)
                continue
            x = np.zeros(count + 2 * RADIUS, dtype=np.float32)
            x[:len(section)] = section
            frames = np.lib.stride_tricks.sliding_window_view(x, 2 * RADIUS + 1)
            y = np.einsum("ij,kj->ik", frames, self.bank).ravel()
            peak = float(np.max(np.abs(y)))
            if peak > 32700:
                y *= 32700 / peak
            yield np.clip(np.rint(y), -32768, 32767).astype("<i2").tobytes()
        self.tail = bytes(2 * RADIUS) if final else data[2 * pos:]


def convert(pcm, rate=22050):
    if rate == 24000:
        yield from Stream24().push(pcm, final=True)
        return
    if rate != 22050:
        raise ValueError(f"Unsupported TTS sample rate {rate}")
    divisor = gcd(rate, 48000)
    up, down = 48000 // divisor, rate // divisor
    block = rate // 10
    bank = kernels(rate)
    index = np.arange(OUT) * down // up
    src = np.frombuffer(pcm, dtype="<i2")
    remaining = (len(src) * up + down // 2) // down
    for start in range(0, len(src), block):
        count = min(OUT, remaining)
        remaining -= count
        left = start - RADIUS
        right = start + block + RADIUS
        lo, hi = max(0, left), min(len(src), right)
        x = np.zeros(right - left, np.float32)
        x[lo - left : hi - left] = src[lo:hi]
        if not np.any(x):
            yield bytes(2 * count)
            continue
        frames = np.lib.stride_tricks.sliding_window_view(x, 2 * RADIUS + 1)
        # Keep both sides of each 100 ms boundary in the convolution.
        rows = (count + up - 1) // up
        windows = frames[index[: rows * up]].reshape(rows, up, -1)
        y = np.einsum("ijk,jk->ij", windows, bank).ravel()[:count]
        yield np.clip(np.rint(y), -32768, 32767).astype("<i2").tobytes()
