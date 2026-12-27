"""Упаковка неизменяемого выпуска и подготовка только разрешённых файлов образа."""

import hashlib
import json
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "voices/alisa"
BUILD = ROOT / "build"
MANIFEST = (CONFIG / "manifest.json").read_bytes()
MODEL = json.loads(MANIFEST)
VERSION = MODEL["version"]
NAME = f"pulsar-{VERSION}.tar.gz"
RELEASE = f"https://github.com/Morvex885/pulsar-voices/releases/download/{VERSION}/{NAME}"
SOURCES = {
    "piper": (
        "https://codeload.github.com/OHF-Voice/piper1-gpl/tar.gz/639388b6317fc4731e91d53da42aea68fd4166ff",
        "a7045b7ef4268d1088047c20a69ae447b552e579dacb42d3dc18f53576aa54ce",
    ),
    "espeak": (
        "https://codeload.github.com/espeak-ng/espeak-ng/tar.gz/724808c5a83f9ef95fdd0db886ba7ba537ff224a",
        "7d8ebd78201923a443245362a928999977d1721c3eeba596eafc6ea8db7e243c",
    ),
    "num2words": (
        "https://files.pythonhosted.org/packages/f6/58/ad645bd38b4b648eb2fc2ba1b909398e54eb0cbb6a7dbd2b4953e38c9621/num2words-0.5.14.tar.gz",
        "b066ec18e56b6616a3b38086b5747daafbaa8868b226a36127e0451c0cf379c6",
    ),
}
FORK = [
    "__init__.py",
    "__main__.py",
    "english_normalizer.py",
    "espeak_fixes.py",
    "handler.py",
    "homographs.py",
    "homographs.txt",
    "russian_normalizer.py",
    "sentence_boundary.py",
    "vse_yoficator.py",
    "yo.dat",
    "yo.txt",
]


def language_files():
    files = {f"wyoming_piper_accent/2.0+/{n}": "wyoming_piper/" + n for n in FORK}
    for name in ("phondata", "phondata-manifest", "phonindex", "phontab", "ru_dict"):
        files["espeak-ng-data/" + name] = "espeak-ng-data/" + name
    return files


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(path, expected):
    if path.is_symlink() or not path.is_file() or digest(path) != expected:
        raise ValueError(f"Ошибка проверки SHA-256: {path}")


def download(url, expected, path):
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            part = Path(tmp) / "archive"
            with urllib.request.urlopen(url, timeout=90) as response, part.open("xb") as out:
                if not response.url.startswith("https://"):
                    raise ValueError("Требуется HTTPS")
                shutil.copyfileobj(response, out)
            verify(part, expected)
            part.rename(path)
    verify(path, expected)
    return path


def source(name):
    return download(*SOURCES[name], BUILD / "sources" / f"{name}.tar.gz")


def fork_files(dest, names, *, revision, archive_path):
    # Не извлекаем посторонние модели и инструменты из репозитория автора.
    todo = {f"espeak-ng-data-{revision}/{name}": dest / local for name, local in names.items()}
    with tarfile.open(archive_path, "r|gz") as archive:
        for entry in archive:
            if entry.name in todo:
                copy_member(archive, entry, todo.pop(entry.name))
    if todo:
        raise ValueError(f"Не найдены файлы: {list(todo)}")


def copy_member(archive, entry, target):
    if entry.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or entry.issparse():
        raise ValueError(f"Не обычный файл: {entry.name}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with archive.extractfile(entry) as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst)


def unpack(path, expected, dest, manifest=MANIFEST):
    verify(path, expected)
    dest.mkdir()
    requested = dict(json.loads(manifest)["files"])
    requested["manifest.json"] = {
        "size": len(manifest),
        "sha256": hashlib.sha256(manifest).hexdigest(),
    }
    with tarfile.open(path, "r|gz") as archive:
        for entry in archive:
            # Список берём из Git, не из недоверенного архива. pop запрещает дубликаты.
            record = requested.pop(entry.name, None)
            if not record or record["size"] != entry.size:
                raise ValueError(f"Неожиданный файл, дубль или размер: {entry.name}")
            target = dest / entry.name
            if entry.name.startswith("/") or ".." in Path(entry.name).parts:
                raise ValueError("Недопустимый путь")
            copy_member(archive, entry, target)
            verify(target, record["sha256"])
    if requested:
        raise ValueError(f"Не хватает файлов: {list(requested)}")


def expected_hash():
    checksum, name = (CONFIG / "SHA256SUMS").read_text().split()
    if name != NAME:
        raise ValueError("Имя выпуска не соответствует manifest.json")
    return checksum
