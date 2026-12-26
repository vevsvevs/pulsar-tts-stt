"""Build GigaAM v4 ONNX/INT8 from original checkpoints in a build environment.

Requires the pinned GigaAM and onnx-asr source wrapper documented in
 docs/model-work.md. Never imported by the application container. The output
 is publishable only if all four adapter/head regressions pass.
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


GIGAAM_REV = '323ca6982c2238f9a7dd728e769dce09e1bcb908'
ONNX_ASR_REV = 'caa76298c5e42c970feabffb27dbfb39d103944a'
def variants(generation=4):
    if not isinstance(generation, int) or not 4 <= generation <= 99:
        raise ValueError("Unsupported GigaAM generation")
    c, r = f"v{generation}_ctc", f"v{generation}_rnnt"
    return {
        c: (c, c+"_vocab.txt", (c,)),
        f"v{generation}_e2e_ctc": (c, c+"_e2e_vocab.txt", (c,)),
        r: (r, r+"_vocab.txt", (r+"_encoder", r+"_decoder", r+"_joint")),
        f"v{generation}_e2e_rnnt": (r, r+"_e2e_vocab.txt", (r+"_encoder", r+"_e2e_decoder", r+"_e2e_joint")),
    }


VARIANTS = variants()


def words(text):
    return re.findall(r'[^\W_]+', text.casefold().replace('ё', 'е'), flags=re.UNICODE)


def distance(left, right):
    row = list(range(len(right) + 1))
    for i, a in enumerate(left, 1):
        new = [i]
        for j, b in enumerate(right, 1):
            new.append(min(row[j] + 1, new[-1] + 1, row[j - 1] + (a != b)))
        row = new
    return row[-1]


def check_results(cases, fp32, int8):
    if len(cases) != len(fp32) or len(cases) != len(int8) or len(cases) < 10:
        raise ValueError('Require at least ten paired reference utterances')
    reference = [words(text) for text in cases]
    total = sum(map(len, reference))
    if total < 40 or any(not item for item in reference):
        raise ValueError('Reference corpus must have at least forty words and no empty utterances')
    before = sum(distance(a, words(b)) for a, b in zip(reference, fp32, strict=True))
    after = sum(distance(a, words(b)) for a, b in zip(reference, int8, strict=True))
    # This is a regression gate on the supplied corpus, not a population WER
    # claim. Reject models with a poor FP32 baseline, including broken export.
    if before / total > .25 or after / total > .25 or after - before > max(1, total * .02):
        raise ValueError(f'GigaAM regression failed: FP32={before / total:.2%}, INT8={after / total:.2%}')
    return dict(words=total, utterances=len(cases), fp32_wer=before / total, int8_wer=after / total)


def hash_file(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verified_source(path, revision):
    path = path.resolve()
    head = subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD'], text=True).strip()
    dirty = subprocess.check_output(['git', '-C', str(path), 'status', '--porcelain', '--untracked-files=no'], text=True).strip()
    if head != revision or dirty:
        raise ValueError(f'Unexpected source revision or modified checkout: {path.name}')
    return path


def export(output, corpus, gigaam_source, wrapper_source, generation=4,
           gigaam_revision=GIGAAM_REV, wrapper_revision=ONNX_ASR_REV, onnx_asr_version="0.13.0"):
    selected = variants(generation)
    gigaam_source = verified_source(gigaam_source, gigaam_revision)
    wrapper_source = verified_source(wrapper_source, wrapper_revision)
    sys.path[:0] = [str(gigaam_source), str(wrapper_source)]
    license_path = gigaam_source / 'LICENSE'

    import gc
    import importlib.metadata
    import numpy as np
    import onnx_asr
    import onnxruntime as ort
    import soundfile as sf
    import torch
    from onnxruntime.quantization import QuantType, quantize_dynamic
    from wrappers.gigaam import GigaamASR

    if output.exists():
        raise FileExistsError(output)
    if importlib.metadata.version('onnx-asr') != onnx_asr_version:
        raise RuntimeError('The exporter must match onnx-asr in the candidate runtime image')
    if not license_path.is_file():
        raise FileNotFoundError(license_path)
    rows = json.loads(corpus.read_text(encoding='utf-8'))
    texts, audio = [], []
    for item in rows:
        path = (corpus.parent / item['wav']).resolve()
        if not path.is_relative_to(corpus.parent.resolve()):
            raise ValueError('Corpus path outside its directory')
        a, rate = sf.read(path, dtype='float32')
        if rate != 16000 or a.ndim != 1 or not 3200 <= len(a) <= 320000:
            raise ValueError(f'Expected mono 16 kHz, .2–20 s: {path.name}')
        if not np.all(np.isfinite(a)) or not np.any(a):
            raise ValueError(f'Invalid reference audio: {path.name}')
        audio.append(a)
        texts.append(item['text'])
    check_results(texts, texts, texts)
    torch.set_num_threads(2)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    opts.inter_op_num_threads = 1
    opts.enable_cpu_mem_arena = False
    opts.enable_mem_pattern = False
    out = output.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    manifest = dict(generation=generation, gigaam_revision=gigaam_revision, onnx_asr_revision=wrapper_revision,
                    corpus_sha256=hash_file(corpus),
                    corpus_audio_sha256={row['wav']: hash_file((corpus.parent / row['wav']).resolve()) for row in rows},
                    packages={n: importlib.metadata.version(n) for n in ('torch', 'onnx', 'onnxruntime', 'onnx-asr')},
                    models={})
    with tempfile.TemporaryDirectory(prefix='.gigaam-export-', dir=out.parent) as tmp:
        work = Path(tmp)
        final = work / 'checked'
        final.mkdir()
        for base in (f'v{generation}_ctc', f'v{generation}_rnnt'):
            graphs = work / base
            wrapper = GigaamASR(base, device='cpu')
            wrapper.export(graphs)
            del wrapper
            gc.collect()
            for graph in sorted(graphs.glob('*.onnx')):
                quantize_dynamic(str(graph), str(graph.with_suffix('.int8.onnx')),
                                 weight_type=QuantType.QInt8, op_types_to_quantize=['MatMul', 'Gemm'])
            for key, (family, vocab, parts) in selected.items():
                if family != base:
                    continue
                model = 'gigaam-' + key.replace('_', '-')
                def results(quantization):
                    asr = onnx_asr.load_model(model, path=graphs, quantization=quantization,
                                              sess_options=opts, providers=['CPUExecutionProvider'])
                    try:
                        return [asr.recognize(a, sample_rate=16000) for a in audio]
                    finally:
                        del asr
                        gc.collect()
                quality = check_results(texts, results(None), results('int8'))
                folder = final / key
                folder.mkdir()
                shutil.copyfile(license_path, folder / 'LICENSE.txt')
                for name in ('config.json', vocab, *(p + '.int8.onnx' for p in parts)):
                    shutil.copyfile(graphs / name, folder / name)
                manifest['models'][key] = dict(quality=quality, files={
                    f.name: dict(sha256=hash_file(f), size=f.stat().st_size) for f in sorted(folder.iterdir())
                })
            shutil.rmtree(graphs)
        (final / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        final.rename(out)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--corpus', type=Path, required=True, help='JSON list: wav (relative path), text (spoken words)')
    parser.add_argument('--gigaam-source', type=Path, required=True)
    parser.add_argument('--wrapper-source', type=Path, required=True)
    parser.add_argument('--generation', type=int, default=4)
    parser.add_argument('--gigaam-revision', default=GIGAAM_REV)
    parser.add_argument('--wrapper-revision', default=ONNX_ASR_REV)
    parser.add_argument('--onnx-asr-version', default='0.13.0')
    args = parser.parse_args()
    export(args.output, args.corpus, args.gigaam_source, args.wrapper_source, args.generation,
           args.gigaam_revision, args.wrapper_revision, args.onnx_asr_version)
