"""Independently verify all staged files and INT8 inference on target CPU."""

import argparse
import json
from pathlib import Path
import wave

from gigaam_export import VARIANTS, GIGAAM_REV, ONNX_ASR_REV, hash_file, check_results


def verify(bundle, corpus):
    import numpy as np
    import onnx_asr
    import onnxruntime as ort

    manifest = json.loads((bundle / 'manifest.json').read_text())
    assert manifest['gigaam_revision'] == GIGAAM_REV
    assert manifest['onnx_asr_revision'] == ONNX_ASR_REV
    assert manifest['corpus_sha256'] == hash_file(corpus)
    assert set(manifest['models']) == set(VARIANTS)
    rows = json.loads(corpus.read_text())
    audio, texts = [], []
    for row in rows:
        path = (corpus.parent / row['wav']).resolve()
        assert path.is_relative_to(corpus.parent.resolve())
        assert hash_file(path) == manifest['corpus_audio_sha256'][row['wav']]
        with wave.open(str(path), 'rb') as f:
            assert (f.getframerate(), f.getnchannels(), f.getsampwidth()) == (16000, 1, 2)
            pcm = np.frombuffer(f.readframes(f.getnframes()), dtype='<i2').astype(np.float32)
        audio.append(pcm / 32768)
        texts.append(row['text'])
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    opts.inter_op_num_threads = 1
    opts.enable_mem_pattern = opts.enable_cpu_mem_arena = False
    for key, (_, vocab, parts) in VARIANTS.items():
        folder = bundle / key
        spec = manifest['models'][key]
        wanted = {'LICENSE.txt', 'config.json', vocab, *(p+'.int8.onnx' for p in parts)}
        assert set(spec['files']) == wanted == {p.name for p in folder.iterdir()}
        for name, metadata in spec['files'].items():
            path = folder / name
            assert not path.is_symlink() and path.stat().st_size == metadata['size']
            assert hash_file(path) == metadata['sha256']
        model = onnx_asr.load_model('gigaam-' + key.replace('_', '-'), path=folder, quantization='int8',
                                    sess_options=opts, providers=['CPUExecutionProvider'])
        result = [model.recognize(a, sample_rate=16000) for a in audio]
        quality = check_results(texts, result, result)
        if abs(quality['int8_wer'] - spec['quality']['int8_wer']) > max(.02, 1 / quality['words']):
            raise ValueError(f'{key}: target architecture disagrees with export WER')
        print(key, quality)
        del model


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('corpus', type=Path)
    args = parser.parse_args()
    verify(args.bundle, args.corpus)
