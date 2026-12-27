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


def convert(pcm, rate=22050):
    if rate not in (22050, 24000):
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
        # Only GigaEdge uses 24 kHz. Preserve the waveform if a rare
        # interpolation overshoot would exceed PCM16; leave Alisa unchanged.
        if rate == 24000:
            peak = float(np.max(np.abs(y)))
            if peak > 32700:
                y *= 32700 / peak
        yield np.clip(np.rint(y), -32768, 32767).astype("<i2").tobytes()
