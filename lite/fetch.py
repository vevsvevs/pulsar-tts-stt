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
for name, url in (("espeak", "https://codeload.github.com/espeak-ng/espeak-ng/tar.gz/"), ("num2words", "")):
    if name in PINS:
        pin = PINS[name]
        prepare.download(pin.get("url") or url + pin["rev"], pin["sha"],
                         prepare.BUILD / "sources" / f"{name}.tar.gz")
    else:
        prepare.source(name)
prepare.download(prepare.RELEASE, prepare.expected_hash(), prepare.BUILD / prepare.NAME)
norm = PINS["normalizer"]
prepare.download(
    "https://codeload.github.com/mitrokun/espeak-ng-data/tar.gz/" + norm["rev"],
    norm["sha"],
    prepare.BUILD / "sources/mitrokun.tar.gz",
)


from check_frontend_inputs import catalog_report, validate_fork
validate_fork(prepare.BUILD / "sources/mitrokun.tar.gz", norm["rev"])
print(catalog_report())
