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

# Miniature OCI layers. Exercise the same plan, download, repair and rollback as the UI.
import json
import registry
from email.message import Message
import model_store as store
import settings

with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    variants = ["v4_ctc", "v4_e2e_ctc"]
    blobs = {}
    def pin(content):
        digest = hashlib.sha256(content).hexdigest()
        blobs[registry.blob_url(digest)] = content
        return {"sha256": digest, "size": len(content)}

    specs = {k: {n: pin(n.encode()) for n in g.files(k) if n != "manifest.json"} for k in variants}
    manifest = pin(json.dumps({"gigaam_revision": "a", "onnx_asr_revision": "b",
                               "models": {k: {"files": v} for k, v in specs.items()}}).encode())
    mini = dict(package=registry.PACKAGE, revision="a", wrapper_revision="b", files=specs,
                manifest_sha256=manifest["sha256"], manifest_size=manifest["size"])
    def receive(req, timeout):
        if req == registry.TOKEN_URL:
            result = io.BytesIO(b'{"token":"temporary"}')
            result.url = req
            return result
        assert req.unredirected_hdrs.get('Authorization') == 'Bearer temporary'
        url = req.full_url
        data = blobs[url]
        result = io.BytesIO(data)
        result.url = "https://cdn.example.org/file"
        result.status = 206 if req.has_header("Range") else 200
        result.headers = Message()
        result.headers["Content-Range"] = f"bytes 0-0/{len(data)}"
        return result

    with patch.object(store.edge, "CACHE", root/"edge"), patch.object(store.ru, "CACHE", root/"ru"), \
         patch.dict(g.EXPORTED, {"4": mini}), patch.object(g, "CACHE", root/"stt"), \
         patch.object(store, "DATA", root), patch("urllib.request.urlopen", side_effect=receive) as get:
        cfg = dict(settings.DEFAULTS, tts=False, stt=True, stt_model="GigaAM v4 CTC")
        groups, errors, _ = store.plan(cfg, cfg)
        assert not errors and len(groups[0].urls) == 5
        assert store.install(groups, lambda *args: None) is None
        get.reset_mock()
        first = g.prepare(variants[0], True, g.CACHE, retain=True)
        assert store.plan(cfg, cfg)[0] == []
        get.assert_not_called()
        other = dict(cfg, stt_model="GigaAM v4 E2E CTC")
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            pending, warnings, restored = store.plan(dict(other), cfg)
            assert not pending and warnings[0]["name"] == other["stt_model"] and "source" not in warnings[0]
            assert restored["stt_model"] == cfg["stt_model"]
        groups, _, _ = store.plan(other, cfg)
        assert len(groups[0].urls) == 1
        url = next(iter(groups[0].urls))
        with patch.dict(blobs, {url: b"0"*len(blobs[url])}), patch("time.sleep"):
            assert store.install(groups, lambda *args: None) is groups[0]
            assert g.valid(first, variants[0]) and not (g.CACHE / variants[1]).exists()
        assert store.install(groups, lambda *args: None) is None
        second = g.CACHE / variants[1]
        assert g.valid(second, variants[1])
        assert (first / "v4_ctc.int8.onnx").samefile(second / "v4_ctc.int8.onnx")
        unique_size = sum(len(data) for data in blobs.values())
        assert store.cache_size() == unique_size
        extra = root / "edge" / "copy"
        extra.parent.mkdir()
        extra.write_bytes((second / "v4_ctc.int8.onnx").read_bytes())
        (extra.parent / "symlink").symlink_to(extra)
        assert store.cache_size() == unique_size + extra.stat().st_size
        extra.unlink()
        (second / "v4_ctc_e2e_vocab.txt").unlink()
        assert len(store.plan(other, cfg)[0][0].urls) == 1
        g.prepare(variants[1], True, g.CACHE)
        assert not first.exists() and g.valid(second, variants[1])
        assert store.cache_size() == sum(p.stat().st_size for p in second.iterdir())
print("Anonymous GigaAM downloads, shared layers, offline cache and rollback OK")

# The dashboard preserves old variants through installation and a failed switch.

with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    with patch.object(store, 'DATA', root), patch.object(g, 'CACHE', root / 'gigaam'), \
         patch.object(store.edge, 'CACHE', root / 'edge'), patch.object(store.ru, 'CACHE', root / 'ru'), \
         patch.dict(g.HASHES, hashes), patch('urllib.request.urlopen', side_effect=download) as get:
        cfg = dict(settings.DEFAULTS, stt=True)
        assert cfg['keep_models']
        for k in ('v3_ctc', 'v3_rnnt', 'v3_ctc'):
            g.prepare(k, True, g.CACHE, retain=True)
        assert {p.name for p in g.CACHE.iterdir()} == {'v3_ctc', 'v3_rnnt'}
        get.reset_mock()
        store.cleanup(dict(cfg, stt=False), startup=True)
        assert store.plan(cfg, cfg)[0] == []
        get.assert_not_called()
        store.cleanup(dict(cfg, keep_models=False))
        assert list(g.CACHE.iterdir()) == [g.CACHE / 'v3_ctc']
        store.cleanup(dict(cfg, keep_models=False, stt=False))
        assert not list(g.CACHE.iterdir())
        edge = store.edge.CACHE / 'tts'
        _, _, acoustic = store.edge.resources('tts', acoustic_only=True)
        _, _, text = store.edge.resources('tts', text_only=True, text_stages='n')
        for n in set(acoustic) | set(text):
            (edge/n).parent.mkdir(exist_ok=True, parents=True)
            (edge/n).touch()
        store.cleanup(dict(cfg, keep_models=False, frontend_normalizer='gigaedge'))
        assert {p.relative_to(edge).as_posix() for p in edge.rglob('*') if p.is_file()} == set(text)
        english = edge / 'model/text/ru/english.dict'
        english.parent.mkdir(parents=True, exist_ok=True)
        english.write_bytes(b'dict')
        ru_file = store.ru.CACHE / 'small' / next(iter(store.ru.FILES))
        ru_file.parent.mkdir(parents=True, exist_ok=True)
        ru_file.write_bytes(b'accent')
        active = dict(cfg, stt=False, frontend_foreign='gigaedge', frontend_accent='ruaccent')
        store.cleanup(dict(active, keep_models=False))
        assert english.exists() and ru_file.exists()
        store.cleanup(dict(active, tts=False, keep_models=True))
        assert english.exists() and ru_file.exists()
        store.cleanup(dict(active, tts=False, keep_models=False, frontend_unload_with_tts=False))
        assert not english.exists() and not ru_file.exists() and store.cache_size() == 0
print('Multi-model cache and shared files OK')
