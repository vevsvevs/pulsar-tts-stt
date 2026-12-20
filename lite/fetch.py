"""Prepare pinned public inputs for the HAOS build and its offline tests."""

import prepare
from assets import PINS

if "piper" in PINS:
    source = PINS["piper"]
    prepare.download(
        "https://codeload.github.com/OHF-Voice/piper1-gpl/tar.gz/" + source["rev"],
        source["sha"],
        prepare.BUILD / "sources/piper.tar.gz",
    )
else:
    prepare.source("piper")
for name in ("espeak", "num2words"):
    prepare.source(name)
prepare.download(prepare.RELEASE, prepare.expected_hash(), prepare.BUILD / prepare.NAME)
norm = PINS["normalizer"]
prepare.download(
    "https://codeload.github.com/mitrokun/espeak-ng-data/tar.gz/" + norm["rev"],
    norm["sha"],
    prepare.BUILD / "sources/mitrokun.tar.gz",
)
flash = PINS["flashsr"]
prepare.download(
    "https://huggingface.co/YatharthS/FlashSR/resolve/" + flash["revision"] + "/onnx/model.onnx",
    flash["sha"],
    prepare.BUILD / "flash.onnx",
)
