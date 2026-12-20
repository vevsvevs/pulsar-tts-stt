"""Verify migration, selective updates, failure isolation and rollback offline."""

import hashlib
import tempfile
from pathlib import Path
from unittest.mock import patch

import assets
import prepare

with tempfile.TemporaryDirectory() as work:
    cache = Path(work)
    legacy = cache / "old"
    legacy.write_bytes(b"old")
    sha = prepare.digest(legacy)
    obj = assets.obtain(cache, "old", "unused", sha, False)
    assert obj.read_bytes() == b"old"
    newer = hashlib.sha256(b"new").hexdigest()

    def fetch(url, expected, path):
        path.write_bytes(b"new")
        prepare.verify(path, expected)
        return path

    with patch.object(prepare, "download", side_effect=fetch) as mocked:
        changed = assets.obtain(cache, "old", "url", newer, True)
        assert changed.read_bytes() == b"new" and obj.read_bytes() == b"old"
        assert assets.obtain(cache, "old", "url", newer, True) == changed
        assert mocked.call_count == 1
        changed.write_bytes(b"corrupt")
        assert assets.obtain(cache, "old", "url", newer, True).read_bytes() == b"new"
        assert mocked.call_count == 2
        try:
            assets.obtain(cache, "old", "url", "0" * 64, True)
        except ValueError:
            assert not (cache / "objects" / ("0" * 64)).exists()
        else:
            raise AssertionError("Invalid hash accepted")
    original = assets.CURRENT
    with (
        patch.object(assets, "CURRENT", {**assets.CURRENT, "voice": "0" * 64}),
        patch.dict(assets.PINS, previous=original),
        patch.object(prepare, "download", side_effect=OSError("offline")),
    ):
        dst = assets.stage(prepare.BUILD, cache)
        assert (dst / "voice" / (prepare.MODEL["id"] + ".onnx")).is_file()
print("Cache and offline fallback OK")
