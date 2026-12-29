"""Verified optional RUAccent Small data. Only the image selects the revision."""
import fcntl
import json
import re
import shutil
import tempfile
from pathlib import Path

from gigaedge_models import check, confirmed, download

REPO = "ruaccent/accentuator-v2"
LOCK = Path(__file__).with_suffix(".json")
CACHE = Path("/data/ruaccent")
FILES = frozenset({
    "stress_patch.json.gz", "stress_small/meta.json", "stress_small/model.onnx",
    "homograph_small/cands.json", "homograph_small/ctx_multi.onnx",
    "homograph_small/majority.json", "homograph_small/meta.json",
    "homograph_small/morph_pick.json.gz", "homograph_small/morphdict.json.gz",
    "homograph_small/tokenizer/tokenizer.json", "homograph_small/tokenizer/tokenizer_config.json",
    "homograph_small/var_table.npy", "homograph_small/variants.json",
})


def validate(data):
    if not re.fullmatch("[a-f0-9]{40}", data["revision"]) or set(data["files"]) != FILES:
        raise ValueError("Unexpected RUAccent Small inventory")
    for item in data["files"].values():
        if not re.fullmatch("[a-f0-9]{64}", item["sha256"]) or not 0 < item["size"] < 512 * 1024**2:
            raise ValueError("Invalid RUAccent Small metadata")
    return data["revision"], data["files"]


def prepare(root=CACHE, lock=LOCK):
    baked = Path('/opt/ruaccent/small')
    if root == CACHE and lock == LOCK and baked.is_dir():
        return baked
    revision, files = validate(json.loads(lock.read_text()))
    if root.is_symlink():
        raise ValueError("Invalid RUAccent cache")
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        folder = root / "small"
        if check(folder, files) and clean(folder):
            return folder
        with tempfile.TemporaryDirectory(dir=root) as work:
            staging = Path(work) / "new"
            for name, metadata in files.items():
                current, dest = folder / name, staging / name
                if (not any(p.is_symlink() for p in current.parents if p.is_relative_to(folder))
                        and confirmed(current, metadata)):
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(current, dest)
                else:
                    print("RUAccent Small · загрузка", name, flush=True)
                    download(f"https://huggingface.co/{REPO}/resolve/{revision}/{name}", dest, metadata)
            if not check(staging, files):
                raise ValueError("Invalid RUAccent Small resources")
            old = Path(work) / "old"
            if folder.exists() or folder.is_symlink():
                folder.rename(old)
            try:
                staging.rename(folder)
            except BaseException:
                if old.exists() or old.is_symlink():
                    old.rename(folder)
                raise
    return folder


def clean(folder):
    # The library auto-detects optional dictionaries. Only use verified files.
    return all(not p.is_symlink() and (p.is_dir() or p.relative_to(folder).as_posix() in FILES)
               for p in folder.rglob("*"))


def load_small(threads):
    from ruaccent import RUAccent
    engine = RUAccent()
    engine.load(model="small", workdir=str(prepare()), use_dictionary=False, threads=threads)
    return engine
