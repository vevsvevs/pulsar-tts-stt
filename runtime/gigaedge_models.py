"""Verified optional GigaEdge resources; no remote code or unpinned revisions."""

import hashlib
from functools import lru_cache
import fcntl
import json
import shutil
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote

LOCK = Path(__file__).with_name("gigaedge_models.json")
CACHE = Path("/data/gigaedge")
BUNDLED = Path("/opt/gigaedge/tts")
REPOS = {"tts": "ai-sage/GigaEdge-Models", "function_calling": "ai-sage/GigaEdge-LLM"}
VOICES = {"Alisa": ("ru_RU-alisa-medium", None),
          "GigaEdge · женский": ("ru_RU-gigaedge-female", 1),
          "GigaEdge · мужской": ("ru_RU-gigaedge-male", 2)}
ALIASES = {"alisa": "Alisa", "gigaedge_female": "GigaEdge · женский", "gigaedge_male": "GigaEdge · мужской"}


def voice(value):
    label = ALIASES.get(value, value)
    if label not in VOICES:
        raise ValueError("Unknown TTS model")
    return label


def spec(kind, lock=LOCK):
    repo = REPOS[kind]
    data = json.loads(lock.read_text())[repo]
    return repo, data["revision"], {
        n.removeprefix(kind + "/"): m for n, m in data["files"].items()
        if n.startswith(kind + "/")
    }


def confirmed(path, metadata):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != metadata["size"]:
        return False
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == metadata["sha256"]


def check(folder, files):
    if not folder.is_dir() or folder.is_symlink():
        return False
    for name, metadata in files.items():
        path = folder / name
        if any(p.is_symlink() for p in path.parents if p != folder and p.is_relative_to(folder)):
            return False
        if not confirmed(path, metadata):
            return False
    return True


def download(url, path, metadata, *, progress=None):
    if progress is None:
        from model_store import progress
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as response, part.open("wb") as f:
                if not response.url.startswith("https://"):
                    raise ValueError("HTTPS required")
                progress(url, 0)
                remaining = metadata["size"]
                while chunk := response.read(1024 * 1024):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("Resource larger than expected")
                    f.write(chunk)
                    progress(url, f.tell())
            if remaining or not confirmed(part, metadata):
                raise ValueError("Resource SHA256 mismatch")
            part.replace(path)
            return
        except (OSError, EOFError, ValueError):
            if attempt == 2:
                raise
            time.sleep(2**attempt)
        finally:
            part.unlink(missing_ok=True)


def prepare(kind, root=CACHE, lock=LOCK, *, text_only=False, text_stages=None, acoustic_only=False):
    if kind == "tts" and root == CACHE and lock == LOCK and (BUNDLED / "model/text").is_dir():
        return BUNDLED
    if acoustic_only:
        if kind != "tts" or text_only:
            raise ValueError("Invalid voice selection")
        return BUNDLED
    if root.is_symlink(): raise ValueError("Invalid GigaEdge cache root")
    root.mkdir(parents=True,exist_ok=True)
    with (root/("."+kind+".lock")).open("w") as guard:
        fcntl.flock(guard,fcntl.LOCK_EX)
        folder = _prepare(kind, root, lock, text_only=kind == "tts" or text_only, text_stages=text_stages)
        if kind == "tts":
            return _view(folder.resolve(), BUNDLED)[1]
        return folder


@lru_cache(maxsize=4)
def _view(folder, voice):
    """Native SDK expects one model root. Keep all links out of persistent storage."""
    work = tempfile.TemporaryDirectory(prefix="pulsar-tts-")
    view = Path(work.name) / "tts"
    (view / "model").mkdir(parents=True)
    for path in (voice / "model").iterdir():
        if path.name != "text":
            (view / "model" / path.name).symlink_to(path)
    (view / "model/text").symlink_to(folder / "model/text")
    (view / "meta.json").symlink_to(voice / "meta.json")
    return work, view


def resources(kind, lock=LOCK, *, text_only=False, text_stages=None, acoustic_only=False):
    repo, rev, files=spec(kind,lock)
    if text_only or acoustic_only:
        if kind!="tts": raise ValueError("Only TTS can be partitioned")
        if text_only:
            from frontend_contract import GIGA_FILES
            selected=set().union(*(GIGA_FILES[c] for c in text_stages)) if text_stages is not None else None
            files={name:meta for name,meta in files.items() if (name.startswith("model/text/") and (selected is None or name.rsplit("/",1)[1] in selected))}
        else:
            files={name:meta for name,meta in files.items() if not name.startswith("model/text/")}
    return repo, rev, files


def _prepare(kind,root,lock,*,text_only=False,text_stages=None,acoustic_only=False):
    repo, rev, files = resources(kind, lock, text_only=text_only, text_stages=text_stages,
                                 acoustic_only=acoustic_only)
    if kind!="tts":
        return _prepare_atomic(kind,root,repo,rev,files)
    # Cache one verified union under the original directory. Extend in place
    # only via atomic per-file writes. No concurrent producer for this family,
    # no obsolete resource from another revision is accepted.
    folder=root/kind
    if folder.is_symlink(): raise ValueError("Invalid GigaEdge cache folder")
    if check(folder,files): return folder
    folder.mkdir(parents=True,exist_ok=True)
    for name,meta in files.items():
        path=folder/name
        if any(p.is_symlink() for p in path.parents if p.is_relative_to(folder)):
            raise ValueError("Invalid GigaEdge cache path")
        if confirmed(path,meta): continue
        legacy=root/"tts-frontend"/name
        if kind=="tts" and not any(p.is_symlink() for p in legacy.parents if p.is_relative_to(root)) and confirmed(legacy,meta):
            path.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
                target=Path(tmp)/"resource"
                shutil.copyfile(legacy,target)
                target.replace(path)
        else:
            print("GigaEdge · загрузка",kind,name,flush=True)
            download(f"https://huggingface.co/{repo}/resolve/{rev}/{quote(kind + '/' + name)}",path,meta)
    if not check(folder,files): raise ValueError("GigaEdge cache integrity failure")
    return folder


def _prepare_atomic(kind,root,repo,rev,files):
    # Preserve the original transaction for non-TTS families.
    folder=root/kind
    if check(folder,files): return folder
    with tempfile.TemporaryDirectory(prefix="." + kind + "-", dir=root) as work:
        staging = Path(work) / kind
        staging.mkdir()
        for name, metadata in files.items():
            current = folder / name
            path = staging / name
            if (not folder.is_symlink() and
                not any(p.is_symlink() for p in current.parents if p.is_relative_to(folder)) and
                confirmed(current, metadata)):
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(current, path)
            else:
                print("GigaEdge · загрузка", kind, name, flush=True)
                download(f"https://huggingface.co/{repo}/resolve/{rev}/{quote(kind + '/' + name)}", path, metadata)
        if not check(staging, files):
            raise ValueError("GigaEdge staging integrity failure")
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
