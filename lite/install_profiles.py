"""Build the two isolated text profiles and the alternate Alisa eSpeak data.

Run this inside the assembled Pulsar TTS/STT environment. The current version follows
lite/sources.json. The last Silero code is frozen, including its dictionaries.
Do not install PyTorch or a second copy of the voice or language engine.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sysconfig
import tarfile
import tempfile
import time
import urllib.request

ROOT = Path("/opt/mitrokun")
SOURCE = "https://codeload.github.com/mitrokun/espeak-ng-data/tar.gz/"
SILERO_REV = "c4f38bdb1a402ddd8bce30ad482e6c31aac682a0"
SILERO_SHA256 = "7ff233269888b5a66081644e514ccd811a206794fa036d0fd9de9ef55da7617d"
FOLDER = "wyoming_piper_accent/2.0+/"
# Exact Git blob IDs and sizes at SILERO_REV. Only the files below are used.
SILERO = {
    "ru_dict": (9035344, "e66d3d5aa5f9547bd15a0bab9658db837796f1a1"),
    "__init__.py": (120, "140f88122b22883fd7fc0b7b067048a5ac2662b2"),
    "english_normalizer.py": (10737, "4fdda5012a50d5628f7a7aeb643e0c52c4e95d9e"),
    "espeak_fixes.py": (5813, "c3935cf418be027144ee806e491c38cc519e93ea"),
    "handler.py": (21504, "7892d11697472805228cec7364065eebfc222b32"),
    "homographs.py": (1186, "b28ff33614ac943ac91917dc644f9e15171a54ad"),
    "homographs.txt": (25603, "aadd297327c1ad1b56aa1cdb4e087c81aacd8d95"),
    "russian_normalizer.py": (30196, "a365cd1b04d9a1cedd7b674ac0761bd684aff9e1"),
    "sentence_boundary.py": (7810, "6e8ac41ab7eaaa86885258cdf499835c9aef8698"),
    "user.txt": (1898, "6640c6bc9d4f333b1a24ce1889aac5e052b66193"),
    "vse_yoficator.py": (19770, "a0df16b0e48b8a38f64fceb2466f05e1a07f0b09"),
    "yo.dat": (178635, "2c6057ace33ea956e760401ab2f704c21eb8da7e"),
    "yo.txt": (1266323, "59a13de724511bf21c74f297562b82d9feae2250"),
}


def fetch(target, revision):
    for attempt in range(3):
        try:
            with urllib.request.urlopen(SOURCE + revision, timeout=90) as stream:
                if not stream.url.startswith("https://"):
                    raise ValueError("Non-HTTPS redirect")
                with target.open("wb") as out:
                    shutil.copyfileobj(stream, out)
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def unpack(archive, revision, dest, *, legacy):
    files = {f"espeak-ng-data-{revision}/" +
             ("espeak-ng-data/ru_dict" if name == "ru_dict" else FOLDER + name): name
             for name in SILERO}
    with tarfile.open(archive, "r|gz") as pkg:
        for member in pkg:
            if member.name not in files:
                continue
            name = files.pop(member.name)
            if not member.isfile() or member.issparse() or not 0 < member.size <= 32 * 1024**2:
                raise ValueError(f"Bad profile file {name}")
            with pkg.extractfile(member) as src:
                data = src.read()
            if legacy:
                digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
                if (len(data), digest) != SILERO[name]:
                    raise ValueError(f"Wrong legacy Git blob {name}")
            (dest / name).write_bytes(data)
    if files:
        raise ValueError(f"Missing files {list(files)}")


def install(current=None, legacy=None):
    lock = Path(__file__).with_name("sources.json")
    if not lock.is_file():
        lock = Path("/usr/share/doc/pulsar-tts-stt/lite/sources.json")
    active = json.loads(lock.read_text())["normalizer"]
    packages = Path(sysconfig.get_path("purelib"))
    wy = packages / "wyoming_piper"
    piper = packages / ("piper_tts" if (packages / "piper_tts").is_dir() else "piper")
    espeak = piper / "espeak-ng-data"
    ROOT.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory() as work:
        for label, src, rev in (("ruaccent", current, active["rev"]),
                                ("silero", legacy, SILERO_REV)):
            if src is None:
                src = Path(work) / (label + ".tar.gz")
                fetch(src, rev)
            with src.open("rb") as fp:
                digest = hashlib.file_digest(fp, "sha256").hexdigest()
            expected = active["sha"] if label == "ruaccent" else SILERO_SHA256
            if digest != expected:
                raise ValueError(f"Wrong mitrokun {label} archive SHA-256")
            print("MITROKUN", label, rev, digest, flush=True)
            data = Path(work) / label
            data.mkdir()
            unpack(src, rev, data, legacy=label == "silero")
            dest = ROOT / label
            dest.mkdir()
            for item in data.iterdir():
                if item.name == "ru_dict":
                    continue
                default = wy / item.name
                # user.txt must be the one from the corresponding upstream archive.
                if default.is_file() and default.read_bytes() == item.read_bytes():
                    (dest / item.name).symlink_to(default)
                else:
                    shutil.copyfile(item, dest / item.name)
        if (Path(work) / "ruaccent/ru_dict").read_bytes() != (espeak / "ru_dict").read_bytes():
            raise ValueError("Current data must match installed Piper dictionary")
        target = ROOT / "espeak-ng-data"
        target.mkdir()
        for item in espeak.iterdir():
            if item.name != "ru_dict":
                (target / item.name).symlink_to(item)
        shutil.copyfile(Path(work) / "silero/ru_dict", target / "ru_dict")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--current", type=Path)
    parser.add_argument("--legacy", type=Path)
    install(**vars(parser.parse_args()))

