"""Alisa 22050 -> 48000. Retain the source band, mix only FlashSR's high band."""

from pathlib import Path

import numpy as np
import onnxruntime as ort

BLOCK = 3 * 2205
GUARD = 441
OUT = 3 * 4800
MARGIN = 960
FADE = 240
RADIUS = 56


def phases(rate):
    # Both ratios repeat after 20 ms. Store one period, even for long windows.
    pos = np.arange(rate // 50) * 441
    base = (pos // (rate // 50)).astype(np.int32)
    frac = (pos % (rate // 50)) / (rate // 50)
    t = np.arange(-RADIUS, RADIUS + 1) - frac[:, None]
    cutoff = min(1.0, rate / 22050) * 0.966
    k = np.sinc(t * cutoff) * np.kaiser(2 * RADIUS + 1, 9)
    return base, (k / k.sum(axis=1, keepdims=True)).astype(np.float32)


def resample(frames, bank, periods):
    base, kernel = bank
    # Keep temporary copies bounded while processing up to 340 ms.
    result = np.empty((periods, len(base)), np.float32)
    for i in range(0, periods, 5):
        rows = result[i : i + 5]
        indices = base + np.arange(i, i + len(rows))[:, None] * 441
        np.einsum("ijk,jk->ij", frames[indices], kernel, out=rows)
    return result.ravel()


def bandpass():
    n = np.arange(-128, 129)

    def lp(hz):
        f = hz / 24000
        return f * np.sinc(f * n)

    return ((lp(20000) - lp(10900)) * np.kaiser(len(n), 9)).astype(np.float32)


class Enhancer:
    def __init__(self, threads=1):
        path = Path(__file__).with_name("flash.onnx")
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        options.enable_mem_pattern = options.enable_cpu_mem_arena = False
        self.net = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
        self.original = phases(48000)
        self.down = phases(16000)
        self.fir = bandpass()

    def convert(self, pcm, neural=True):
        src = np.frombuffer(pcm, dtype="<i2")
        length = round(len(src) * 320 / 147)
        tail = None
        fade = np.linspace(0, 1, FADE, dtype=np.float32)
        for start in range(0, len(src), BLOCK):
            count = min(OUT, length - start // BLOCK * OUT)
            # Pad only the last partial 100 ms, including for very short replies.
            periods = 5 * ((count + 4799) // 4800) + 2
            left = start - GUARD - RADIUS
            right = left + periods * 441 + 2 * RADIUS
            x = np.zeros(right - left, np.float32)
            lo, hi = max(0, left), min(len(src), right)
            x[lo - left : hi - left] = src[lo:hi]
            if not np.any(x):
                tail = None
                yield bytes(count * 2)
                continue
            x *= 1 / 32768
            frames = np.lib.stride_tricks.sliding_window_view(x, 2 * RADIUS + 1)
            part = slice(MARGIN, MARGIN + count)
            y = resample(frames, self.original, periods)[part]
            if neural:
                low = resample(frames, self.down, periods)[None, :]
                generated = self.net.run(["reconstruction"], {"audio_values": low})[0].reshape(-1)
                # FlashSR normalizes every window independently. Restore local
                # level before filtering and crossfade 5 ms of common context.
                if not np.all(np.isfinite(generated)):
                    generated = np.zeros_like(generated)
                generated *= (
                    np.linalg.norm(low.ravel()) * np.sqrt(3) / max(np.linalg.norm(generated), 1e-6)
                )
                high = np.convolve(generated, self.fir, mode="same")[MARGIN:]
                if tail is not None:
                    high[:FADE] = tail * (1 - fade) + high[:FADE] * fade
                tail = high[OUT : OUT + FADE].copy()
                y += high[:count]
                excess = np.maximum(np.abs(y) - 0.97, 0)
                y -= np.sign(y) * (excess - 0.029 * np.tanh(excess / 0.029))
            yield np.clip(np.rint(y * 32768), -32768, 32767).astype("<i2").tobytes()
