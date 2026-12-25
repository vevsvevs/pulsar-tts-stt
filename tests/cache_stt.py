"""Simulate atomic selection, verified hits, failed downloads and offline rollback."""

import hashlib
import io
import tempfile
from pathlib import Path
from unittest.mock import patch

import gigaam as g

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / 'models'

    def download(url, timeout):
        assert timeout > 0 and url.startswith(g.BASE)
        response = io.BytesIO(url.removeprefix(g.BASE).encode())
        response.url = url
        return response

    hashes = {n: hashlib.sha256(n.encode()).hexdigest() for n in g.HASHES}
    with patch.dict(g.HASHES, hashes), patch('urllib.request.urlopen', side_effect=download) as get:
        g.prepare('v3_ctc', False, root)
        assert not root.exists()
        for key in (k for k in g.MODELS.values() if k.startswith("v3_")):
            folder = g.prepare(key, True, root)
            assert list(root.iterdir()) == [folder]
            get.reset_mock()
            g.prepare(key, True, root)
            get.assert_not_called()
            (folder / 'config.json').write_bytes(b'bad')
            (folder / 'bad.part').touch()
            g.prepare(key, True, root)
            get.assert_called_once()
            assert (folder / 'config.json').read_bytes() == b'config.json'
            assert not (folder / 'bad.part').exists()
        old = folder
        with patch('time.sleep'), patch('urllib.request.urlopen', side_effect=OSError('offline')):
            try:
                g.prepare('v3_ctc', True, root)
            except OSError:
                pass
            else:
                raise AssertionError('Expected failed switch')
            assert list(root.iterdir()) == [old]
            assert g.cached(root) == ('v3_e2e_rnnt', old)
        with patch('time.sleep'), patch('urllib.request.urlopen', side_effect=lambda *a, **kw: download(g.BASE + 'corrupt', 40)):
            try:
                g.prepare('v3_ctc', True, root)
            except ValueError as exc:
                assert 'SHA-256' in str(exc)
            else:
                raise AssertionError('Cache accepted corrupt bytes')
            assert list(root.iterdir()) == [old]
            assert g.cached(root) == ('v3_e2e_rnnt', old)
        folder = g.prepare('v3_ctc', True, root)
        assert list(root.iterdir()) == [folder]
        g.prepare('v3_ctc', False, root)
        assert not list(root.iterdir())
print('STT cache OK')

# Exercise the original-v4 fallback pins with miniature files, even if a newer v4 export exists.
g.EXPORTED.pop("4", None)
import json
import tarfile

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / 'models'
    key = 'v4_e2e_ctc'
    def sha(blob):
        return hashlib.sha256(blob).hexdigest()
    payloads = {n: n.encode() for n in g.files(key) if n != 'manifest.json'}
    manifest = json.dumps({
        'gigaam_revision': g.V4_REVISION,
        'models': {key: {'files': {n: {'size': len(b), 'sha256': sha(b)}
                                for n, b in payloads.items()}}},
    }).encode()
    def bundle(extra=False):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode='w:gz') as tar:
            for n, data in payloads.items():
                e = tarfile.TarInfo(key + '/' + n)
                e.size = len(data)
                tar.addfile(e, io.BytesIO(data))
            if extra:
                e = tarfile.TarInfo(key + '/../outside')
                e.size = 1
                tar.addfile(e, io.BytesIO(b'x'))
        return out.getvalue()
    archive = bundle()
    def download_v4(path, digest, base, size):
        assert base == g.V4_BASE
        data = manifest if path.name == 'manifest.json' else archive
        assert digest == sha(data)
        if path.name != 'manifest.json':
            assert size == len(data)
        path.write_bytes(data)
    with patch.object(g, 'V4_MANIFEST', sha(manifest)), \
         patch.dict(g.V4_ARCHIVES, {key: (sha(archive), len(archive))}), \
         patch.object(g, 'fetch', side_effect=download_v4) as fetch:
        folder = g.prepare(key, True, root)
        assert g.valid(folder, key) and g.cached(root) == (key, folder)
        assert sorted(p.name for p in folder.iterdir()) == sorted(g.files(key))
        fetch.reset_mock()
        g.prepare(key, True, root)
        fetch.assert_not_called()
        with patch.object(g, 'fetch', side_effect=OSError('offline')):
            try:
                g.prepare('v3_ctc', True, root)
            except OSError:
                pass
            else:
                raise AssertionError('Expected failed switch')
        assert g.cached(root) == (key, folder)
        archive = bundle(extra=True)
        with patch.dict(g.V4_ARCHIVES, {key: (sha(archive), len(archive))}):
            incoming = Path(tmp) / 'stage'
            incoming.mkdir()
            try:
                g.stage_v4(incoming, key)
            except ValueError:
                pass
            else:
                raise AssertionError('Unsafe archive accepted')
        assert not (Path(tmp) / 'outside').exists()
    (folder / 'manifest.json').write_text('{}')
    assert not g.valid(folder, key)
print('STT v4 cache OK')
