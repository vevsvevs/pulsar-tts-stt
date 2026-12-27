"""Install only the verified Alisa weights, metadata and distribution notices."""
import shutil
import tempfile
from pathlib import Path

import prepare

with tempfile.TemporaryDirectory() as work:
    src = Path(work) / "verified"
    prepare.unpack(prepare.BUILD / prepare.NAME, prepare.expected_hash(), src)
    voice = prepare.MODEL["id"] + ".onnx"
    if {p.name for p in (src / "voice").iterdir()} != {voice, voice + ".json"}:
        raise ValueError("Unexpected voice contents")
    shutil.copytree(src / "voice", "/bundle/voice")
    doc = Path("/bundle/usr/share/doc/pulsar-tts-stt/alisa")
    doc.mkdir(parents=True)
    for name in ("NOTICE", "LICENSE", "manifest.json"):
        shutil.copyfile(src / name, doc / name)
    shutil.copytree(src / "licenses", doc / "licenses")
