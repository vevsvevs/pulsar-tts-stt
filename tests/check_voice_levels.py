"""Lightweight regression check and report on release WAVs (no extra synthesis)."""
import math
import sys
import wave
from array import array
from pathlib import Path


def levels(path):
    with wave.open(str(path), 'rb') as wav:
        assert wav.getnchannels() == 1 and wav.getsampwidth() == 2, path
        rate = wav.getframerate()
        samples = array('h', wav.readframes(wav.getnframes()))
    if sys.byteorder != 'little':
        samples.byteswap()
    peak = max(map(abs, samples))
    rms = math.sqrt(sum(x*x for x in samples) / len(samples))
    assert rms > 0 and peak > 0, path
    db = lambda value: 20 * math.log10(value / 32768)
    return rate, db(rms), db(peak), peak


def main(directory):
    for mode, alisa_mode, rate in [('native', 'lite', 24000), ('resample48','resample48',48000)]:
        arate, alisa, apeak, _ = levels(directory / (alisa_mode+'-0.wav'))
        assert arate == (22050 if mode == 'native' else 48000)
        print(f'{mode}: Alisa {alisa:.1f} dBFS RMS, peak {apeak:.1f} dBFS')
        for speaker in ('female', 'male'):
            path = directory / f'gigaedge-{speaker}-{mode}-0.wav'
            actual, rms, peak_db, peak = levels(path)
            delta = rms - alisa
            print(f'{mode}: GigaEdge {speaker} {rms:.1f} dBFS RMS, peak {peak_db:.1f} dBFS; vs Alisa {delta:+.1f} dB', flush=True)
            assert actual == rate and peak < 32767, path
            # A broad band protects against serious gain regression after an
            # upstream model change; voice timbre and natural dynamics differ.
            assert -4.5 <= delta <= 4.0, (path, delta)


if __name__ == '__main__':
    main(Path(sys.argv[1]))
