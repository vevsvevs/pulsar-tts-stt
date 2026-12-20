"""Piper sentence PCM16 mono to 48 kHz, with bounded temporary buffers."""

import numpy as np

RADIUS = 56
BLOCK = 2205
OUT = 4800


def kernels():
    # 320 phases for the reduced 48000/22050 ratio. Match the HQ1 A/B control.
    phase = (np.arange(320) * 147 % 320) / 320
    t = np.arange(-RADIUS, RADIUS + 1) - phase[:, None]
    k = np.sinc(t * 0.966) * np.kaiser(2 * RADIUS + 1, 9)
    return (k / k.sum(axis=1, keepdims=True)).astype(np.float32)


BANK = kernels()
INDEX = np.arange(OUT) * 147 // 320


def convert(pcm):
    src = np.frombuffer(pcm, dtype="<i2")
    remaining = (len(src) * 320 + 73) // 147
    for start in range(0, len(src), BLOCK):
        count = min(OUT, remaining)
        remaining -= count
        left = start - RADIUS
        right = start + BLOCK + RADIUS
        lo, hi = max(0, left), min(len(src), right)
        x = np.zeros(right - left, np.float32)
        x[lo - left : hi - left] = src[lo:hi]
        if not np.any(x):
            yield bytes(2 * count)
            continue
        frames = np.lib.stride_tricks.sliding_window_view(x, 2 * RADIUS + 1)
        # Keep both sides of each 100 ms boundary in the convolution.
        rows = (count + 319) // 320
        windows = frames[INDEX[: rows * 320]].reshape(rows, 320, -1)
        y = np.einsum("ijk,jk->ij", windows, BANK).ravel()[:count]
        yield np.clip(np.rint(y), -32768, 32767).astype("<i2").tobytes()
