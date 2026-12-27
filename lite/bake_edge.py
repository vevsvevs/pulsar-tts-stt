"""Install both GigaEdge speakers from one verified acoustic bundle."""
from pathlib import Path
from urllib.parse import quote

from gigaedge_models import check, download, resources

repo, revision, files = resources("tts", acoustic_only=True)
root = Path("/opt/gigaedge/tts")
for name, meta in sorted(files.items()):
    url = f"https://huggingface.co/{repo}/resolve/{revision}/tts/{quote(name)}"
    download(url, root / name, meta, progress=lambda *_: None)
if not files or not check(root, files) or (root / "model/text").exists():
    raise ValueError("Invalid voice bundle")
