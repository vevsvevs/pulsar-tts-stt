"""Simulate selection, cache hits, interruption and integrity errors offline."""

import hashlib
import io
import tempfile
from pathlib import Path
from unittest.mock import patch

import gigaam as g

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "models"

    def download(url, timeout):
        assert timeout > 0 and url.startswith(g.BASE)
        assert len(list(root.iterdir())) == 1
        response = io.BytesIO(url.removeprefix(g.BASE).encode())
        response.url = url
        return response

    hashes = {n: hashlib.sha256(n.encode()).hexdigest() for n in g.HASHES}
    with patch.dict(g.HASHES, hashes), patch("urllib.request.urlopen", side_effect=download) as get:
        g.prepare("v3_ctc", False, root)
        assert not root.exists()
        for key in g.MODELS.values():
            folder = g.prepare(key, True, root)
            assert list(root.iterdir()) == [folder]
            get.reset_mock()
            g.prepare(key, True, root)
            get.assert_not_called()
            (folder / "config.json").write_bytes(b"bad")
            (folder / "bad.part").touch()
            g.prepare(key, True, root)
            get.assert_called_once()
            assert (folder / "config.json").read_bytes() == b"config.json"
            assert not (folder / "bad.part").exists()
        g.prepare("v3_ctc", False, root)
        assert not list(root.iterdir())
        with (
            patch("time.sleep"),
            patch(
                "urllib.request.urlopen",
                side_effect=lambda *a, **kw: download(g.BASE + "corrupt", 40),
            ),
        ):
            try:
                g.prepare("v3_ctc", True, root)
            except ValueError as exc:
                assert "SHA-256" in str(exc)
            else:
                raise AssertionError("Cache accepted corrupt bytes")
            assert not list((root / "v3_ctc").iterdir())
print("STT cache OK")
