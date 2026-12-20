"""Run with the runtime NumPy version in the built image."""

import numpy as np
from resampler import convert


def render(x):
    pcm = np.asarray(x, dtype="<i2").tobytes()
    y = np.frombuffer(b"".join(convert(pcm)), dtype="<i2")
    assert len(y) == round(len(x) * 320 / 147)
    return y


for size in [0, 1, 147, 2204, 2205, 2206, 4411, 22050]:
    assert not render(np.zeros(size)).any()
for freq in [440, 5000, 9000]:
    wave = np.rint(16000 * np.sin(2 * np.pi * freq * np.arange(22050) / 22050))
    got = render(wave)
    ref = 16000 * np.sin(2 * np.pi * freq * np.arange(48000) / 48000)
    assert np.max(abs(got[160:-160] - ref[160:-160])) < 4
print("Resampler length, silence and sine continuity OK")
