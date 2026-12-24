"""Run with the runtime NumPy version in the built image."""

import numpy as np
from resampler import convert


def render(x, rate):
    pcm = np.asarray(x, dtype="<i2").tobytes()
    y = np.frombuffer(b"".join(convert(pcm, rate)), dtype="<i2")
    assert len(y) == round(len(x) * 48000 / rate)
    return y


for rate in (22050, 24000):
    for size in [0, 1, 147, rate // 10 - 1, rate // 10, rate // 10 + 1, rate]:
        assert not render(np.zeros(size), rate).any()
    for freq in [440, 5000, 9000]:
        wave = np.rint(16000 * np.sin(2 * np.pi * freq * np.arange(rate) / rate))
        got = render(wave, rate)
        ref = 16000 * np.sin(2 * np.pi * freq * np.arange(48000) / 48000)
        assert np.max(abs(got[160:-160] - ref[160:-160])) < 4
print("Resampler length, silence and sine continuity OK")
