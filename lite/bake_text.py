"""Fetch only the locked text assets, independently of voices and application code."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote
import sys

from gigaedge_models import check, download, resources

if sys.argv[1] == "gigaedge":
    repo, rev, files = resources('tts', text_only=True)
    root = Path("/opt/gigaedge/tts")

    def get(row):
        name, metadata = row
        url = f'https://huggingface.co/{repo}/resolve/{rev}/tts/{quote(name)}'
        download(url, root / name, metadata, progress=lambda *_: None)

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(get, files.items()))
    if not files or not check(root, files):
        raise ValueError("Invalid GigaEdge text files")
elif sys.argv[1] == "ruaccent":
    import json
    from ruaccent_models import LOCK, validate, REPO, clean

    rev, files = validate(json.loads(LOCK.read_text()))
    root = Path('/opt/ruaccent/small')
    for name, metadata in files.items():
        url = f'https://huggingface.co/{REPO}/resolve/{rev}/{quote(name)}'
        download(url, root / name, metadata, progress=lambda *_: None)
    if not check(root, files) or not clean(root):
        raise ValueError("Invalid RUAccent text files")
else:
    raise ValueError("Unsupported text profile")
