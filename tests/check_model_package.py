"""From an empty directory, exercise the same plan and install path as the UI."""
from pathlib import Path
import tempfile
from unittest.mock import patch

import gigaam
import model_store
import settings

with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    gigaam.CACHE = root / "models"
    model_store.DATA = root
    for label, key in gigaam.MODELS.items():
        if key not in gigaam.V4_PARTS:
            continue
        cfg = dict(settings.DEFAULTS, tts=False, stt=True, stt_model=label)
        pending = list(model_store.groups(cfg))
        for url, size in pending[0].urls.items():
            assert model_store.probe(url, size) == size
        pending, warnings, restored = model_store.plan(cfg, cfg)
        assert not warnings and not restored
        print(label, model_store.describe(pending), flush=True)
        progress = []
        assert model_store.install(pending, lambda *row: progress.append(row)) is None
        assert progress[-1][1] == progress[-1][2]
        with patch("urllib.request.urlopen", side_effect=AssertionError("network on cache hit")):
            assert model_store.plan(cfg, cfg) == ([], [], {})
            assert gigaam.valid(gigaam.prepare(key, True, gigaam.CACHE, retain=True), key)
        print("Verified offline", label, flush=True)
