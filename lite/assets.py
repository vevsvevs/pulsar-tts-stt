"""Use only pins from the read-only image, including the rollback pair."""

import json
import os
import shutil
import tarfile
import tempfile
from pathlib import Path

import prepare

PINS = json.loads(Path(__file__).with_name("sources.json").read_text())
CURRENT = {
    "version": prepare.VERSION,
    "voice": prepare.expected_hash(),
    "normalizer": PINS["normalizer"],
}


def obtain(cache, legacy, url, sha, online):
    target = cache / "objects" / sha
    target.parent.mkdir(parents=True, exist_ok=True)
    for candidate in (target, cache / legacy):
        if candidate.is_file() and not candidate.is_symlink() and prepare.digest(candidate) == sha:
            if candidate == target:
                return target
            with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                stage = Path(tmp) / "migrate"
                try:
                    os.link(candidate, stage)
                except OSError:
                    shutil.copyfile(candidate, stage)
                stage.replace(target)
            return target
    if not online:
        raise FileNotFoundError(f"Нет проверенного архива {legacy}")
    print(f"Загрузка {legacy} · SHA-256 {sha[:12]}")
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        part = prepare.download(url, sha, Path(tmp) / "new")
        part.replace(target)
    return target


def resources(cache, pins, online):
    name = f"pulsar-{pins['version']}.tar.gz"
    voice = obtain(cache, name, prepare.RELEASE, pins["voice"], online)
    source = pins["normalizer"]
    url = "https://codeload.github.com/mitrokun/espeak-ng-data/tar.gz/" + source["rev"]
    overlay = obtain(cache, "sources/mitrokun.tar.gz", url, source["sha"], online)
    return voice, overlay


def stage(cache, root):
    for index, pins in enumerate((CURRENT, PINS["previous"])):
        dst = root / str(index)
        try:
            voice, overlay = resources(cache, pins, index == 0)
            manifest = prepare.MANIFEST
            if pins["voice"] != CURRENT["voice"]:
                with tarfile.open(voice, "r:gz") as archive:
                    manifest = archive.extractfile("manifest.json").read(1024 * 1024)
                old = json.loads(manifest)
                if old["id"] != prepare.MODEL["id"] or old["sample_rate"] != 22050:
                    raise ValueError("Несовместимый голос")
            prepare.unpack(voice, pins["voice"], dst, manifest)
            rev = pins["normalizer"]["rev"]
            prepare.fork_files(
                dst / "wyoming_piper",
                {f"wyoming_piper_accent/2.0+/{n}": n for n in prepare.FORK},
                revision=rev,
                archive_path=overlay,
            )
        except (OSError, ValueError, KeyError, tarfile.TarError, EOFError) as exc:
            if index or CURRENT == PINS["previous"]:
                raise
            print(f"Обновление данных не удалось ({exc}). Проверка предыдущего комплекта.")
            continue
        model = json.loads(manifest)
        print(
            f"Голос {pins['version']} · эпоха {model.get('epoch')} · таблицы eSpeak {model['dictionary']['revision'][:12]} · нормализатор {rev[:12]}"
        )
        if index:
            print("Используется предыдущий комплект. Повтор обновления при следующем запуске.")
        else:
            keep = {
                p[k] if k == "voice" else p[k]["sha"]
                for p in (CURRENT, PINS["previous"])
                for k in ("voice", "normalizer")
            }
            for path in (cache / "objects").iterdir():
                if (
                    len(path.name) == 64
                    and set(path.name) <= set("0123456789abcdef")
                    and path.name not in keep
                    and path.is_file()
                ):
                    path.unlink()
        return dst
    raise RuntimeError("Нет рабочего комплекта")
