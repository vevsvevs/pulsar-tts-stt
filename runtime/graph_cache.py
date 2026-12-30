"""CPU ONNX graph reuse. Only immutable voice graphs go to disk, never user data."""
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path('/data/graph-cache')
NATIVE = Path('/usr/local/bin/pulsar-gigaedge-tts')


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def fingerprint(*inputs):
    # A model optimized for another CPU or runtime may not even load here.
    flags = sorted({line.strip() for line in Path('/proc/cpuinfo').read_text().splitlines()
                    if line.split(':')[0].strip() in {'model name', 'flags', 'Features',
                                                     'CPU implementer', 'CPU part', 'microcode'}})
    data = [1, os.getenv('PULSAR_CACHE_SESSION'), os.uname().machine, flags, *inputs]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def enabled():
    return os.environ.get('PULSAR_GRAPH_CACHE', '1') != '0'


def _digests(folder, names):
    hashes = {}
    for name in names:
        item = folder / name
        info = item.lstat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size < 128 * 1024**2:
            raise ValueError('bad graph')
        hashes[name] = digest(item)
    return hashes


def valid(folder, key, names):
    try:
        index = folder / 'index.json'
        if folder.is_symlink() or index.is_symlink() or index.stat().st_size > 8192:
            return False
        state = json.loads(index.read_bytes())
        return state.get('key') == key and state['sha256'] == _digests(folder, names)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return False


def _discard(folder, names):
    if folder.is_symlink() or not folder.is_dir():
        return
    for path in folder.iterdir():
        if (path.name == 'index.json' or path.name in names) and stat.S_ISREG(path.lstat().st_mode):
            path.unlink()
    if not any(folder.iterdir()):
        folder.rmdir()


def discard_exports(root, family, names, *, startup=False):
    """Only our named graphs and temporary exports, never an arbitrary subtree."""
    if any(p.is_symlink() for p in reversed(root.parents)) or root.is_symlink() or not root.is_dir():
        return
    if startup:
        _discard(root / family, names)
        lock = root / (family + '.lock')
        if not lock.is_symlink() and lock.is_file():
            lock.unlink()
    # TemporaryDirectory used an eight-character random suffix in previous builds.
    pattern = re.compile(r'\.' + re.escape(family) + r'-(?:tmp[a-z0-9_]*|[a-z0-9_]{8})')
    for folder in root.iterdir():
        if not pattern.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        for child in ('old', 'new'):
            _discard(folder / child, names)
        _discard(folder, names)


def cached(family, key, names, build, *, root=None):
    """Serialize writers across processes and publish only a complete set."""
    root = ROOT if root is None else root
    if any(p.is_symlink() for p in reversed(root.parents)):
        raise PermissionError('unsafe graph cache parent')
    root.mkdir(exist_ok=True, mode=0o700)
    st = root.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise PermissionError('unsafe graph cache')
    dest = root / family
    fd = os.open(root / (family + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+b') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if valid(dest, key, names):
            return dest, True
        # TemporaryDirectory will dispose of the previous tree after publication.
        # Leave unrecognised contents alone and use the original model instead.
        if dest.is_symlink() or (dest.exists() and any(
                (p.name != 'index.json' and p.name not in names) or not stat.S_ISREG(p.lstat().st_mode)
                for p in dest.iterdir())):
            raise ValueError('unsafe graph path')
        discard_exports(root, family, names)
        with tempfile.TemporaryDirectory(prefix='.' + family + '-tmp', dir=root) as work:
            staging = Path(work) / 'new'
            staging.mkdir(mode=0o700)
            build(staging)
            hashes = _digests(staging, names)
            (staging / 'index.json').write_text(json.dumps(dict(key=key, sha256=hashes)))
            if dest.exists():
                dest.rename(Path(work) / 'old')
            staging.replace(dest)
        return dest, False


def optimized_config(raw):
    # Work on the pinned model's YAML mapping, without adding a parser to voice startup.
    # A changed layout falls back to the original config and models.
    key = re.compile(r'(?m)^([ ]*)optimization_level:[^\n]*$')
    if key.search(raw):
        if len(key.findall(raw)) != 1:
            raise ValueError('ambiguous optimization setting')
        return key.sub(r'\1optimization_level: disable', raw)
    params = re.compile(r'(?m)^([ ]*)tts_interpreter_params:[ ]*\n([ ]+)\S')
    matches = params.findall(raw)
    if len(matches) != 1 or len(matches[0][1]) <= len(matches[0][0]):
        raise ValueError('unsupported TTS config')
    pos = params.search(raw).start(2)
    return raw[:pos] + matches[0][1] + 'optimization_level: disable\n' + raw[pos:]


def _edge_export(src, out, threads):
    # Run the heavyweight Python optimizer in a disposable process. The voice
    # worker only needs its native SDK runtime after this one-time export.
    import onnxruntime as rt
    for model in sorted(src.glob('*.onnx')):
        options = rt.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.add_session_config_entry('session.intra_op.allow_spinning', '0')
        options.graph_optimization_level = rt.GraphOptimizationLevel.ORT_ENABLE_EXTENDED
        options.optimized_model_filepath = str(out / model.name)
        rt.InferenceSession(str(model), options, providers=['CPUExecutionProvider'])


@contextmanager
def edge_view(folder, threads):
    """A private SDK directory combines original text/weights and local CPU graphs."""
    if not enabled():
        yield folder
        return
    with tempfile.TemporaryDirectory(prefix='pulsar-graphs-') as work:
        view = Path(work)
        try:
            from importlib.metadata import version
            from gigaedge_models import LOCK
            config = optimized_config((folder / 'config.yaml').read_text())
            src = folder / 'models'
            names = sorted(p.name for p in src.glob('*.onnx'))
            if len(names) != 7:
                raise ValueError('changed acoustic inventory')
            # LOCK pins both the graphs and their external .onnx.data files.
            key = fingerprint(version('onnxruntime'), digest(NATIVE), digest(LOCK),
                              config, threads, [digest(src / name) for name in names])

            def export(out):
                subprocess.run([sys.executable, __file__, str(src), str(out), str(threads), str(os.getpid())],
                               timeout=90, check=True, stderr=subprocess.DEVNULL)

            graphs, hit = cached('gigaedge', key, names, export)
            (view / 'config.yaml').write_text(config)
            (view / 'models').mkdir()
            if (folder / 'text').is_dir():
                (view / 'text').symlink_to((folder / 'text').resolve())
            for p in src.iterdir():
                data = graphs / p.name if p.name in names else p
                (view / 'models' / p.name).symlink_to(data.resolve())
            print('[GigaEdge] Графы ONNX ' + ('из кэша' if hit else 'сохранены'), flush=True)
        except Exception as exc:
            print('[GigaEdge] Штатные графы ONNX, кэш недоступен ' + type(exc).__name__, flush=True)
            view = folder
        yield view


def alisa_voice(voice_class, original, model_path, config_path=None, **options):
    """Construct Piper's pinned CPU voice with its usual SessionOptions and data."""
    if enabled() and not options.get('use_cuda') and not options.get('include_alignments'):
        try:
            import onnxruntime as rt
            try:
                from piper_tts.config import PiperConfig
            except ImportError:
                from piper.config import PiperConfig
            source = Path(model_path)
            cfg = Path(config_path or (str(source) + '.json'))
            key = fingerprint(rt.__version__, os.getenv('TTS_THREADS'), digest(source), digest(cfg))
            session = None

            def export(out):
                nonlocal session
                so = rt.SessionOptions()
                so.optimized_model_filepath = str(out / 'alisa.onnx')
                session = rt.InferenceSession(str(source), so, providers=['CPUExecutionProvider'])

            graphs, hit = cached('alisa', key, ['alisa.onnx'], export)
            if hit:
                so = rt.SessionOptions()
                so.graph_optimization_level = rt.GraphOptimizationLevel.ORT_DISABLE_ALL
                session = rt.InferenceSession(str(graphs / 'alisa.onnx'), so, providers=['CPUExecutionProvider'])
            voice = voice_class(config=PiperConfig.from_dict(json.loads(cfg.read_bytes())), session=session,
                                **{k: Path(options[k]) for k in ('espeak_data_dir', 'download_dir') if options.get(k)})
            print('[Alisa] Граф ONNX ' + ('из кэша' if hit else 'сохранён'), flush=True)
            return voice
        except Exception as exc:
            print('[Alisa] Штатный граф ONNX, кэш недоступен ' + type(exc).__name__, flush=True)
    return original(model_path, config_path, **options)


if __name__ == '__main__':
    import ctypes
    import signal
    # Do not let an orphaned optimizer outlive a force-stopped worker.
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != int(sys.argv[4]):
        sys.exit(1)
    _edge_export(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))
