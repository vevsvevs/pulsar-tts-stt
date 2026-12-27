"""Install the verified Russian text and phoneme data once, at image build time."""
import json
import shutil
import sysconfig
import tempfile
from pathlib import Path

import prepare

pin = json.loads(Path(__file__).with_name("sources.json").read_text())["normalizer"]
archive = Path("/tmp/mitrokun.tar.gz")
prepare.verify(archive, pin["sha"])
packages = Path(sysconfig.get_path("purelib"))
piper = packages / ("piper_tts" if (packages / "piper_tts").is_dir() else "piper")
with tempfile.TemporaryDirectory() as work:
    src = Path(work)
    prepare.fork_files(src, prepare.language_files(), revision=pin["rev"], archive_path=archive)
    wy = src / "wyoming_piper"
    shutil.copyfile(prepare.CONFIG / "user.txt", wy / "user.txt")
    (wy / "voices.json").write_text("{}")
    shutil.copytree(wy, packages / "wyoming_piper", dirs_exist_ok=True)
    shutil.copytree(src / "espeak-ng-data", piper / "espeak-ng-data", dirs_exist_ok=True)
