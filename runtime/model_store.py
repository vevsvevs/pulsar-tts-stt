"""Plan missing files from the same pinned catalogs used by the installers."""
import concurrent.futures
import contextvars
import json
import re
import shutil
import stat
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import frontend_contract as frontend
import gigaam
import gigaedge_models as edge
import ruaccent_models as ru
from settings import SettingsError

DATA = Path('/data')
HF = 'Hugging Face'
# Only active inside a confirmed installation. No URLs come from the client.
transfer = contextvars.ContextVar('transfer', default=None)


def progress(url, received):
    callback = transfer.get()
    if callback:
        callback(url, received)


@dataclass
class Group:
    field: str
    service: str
    label: str
    source: str
    urls: dict
    install: object
    extra: int = 0


def hf_files(folder, base, files):
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError('Invalid cache')
    return {base + quote(name): meta['size'] for name, meta in files.items()
            if not edge.check(folder, {name: meta})}


def edge_options(cfg):
    if cfg['tts']:
        for (field, code), title in zip(frontend.STAGES, ('нормализация', 'иностранные слова', 'ударения')):
            if cfg[field] == 'gigaedge':
                yield field, 'GigaEdge · ' + title, 'tts', dict(text_only=True, text_stages=code)
    if cfg['conversation']:
        yield 'conversation', 'GigaEdge Conversation', 'function_calling', {}


def groups(cfg):
    if cfg['stt']:
        label = cfg['stt_model']
        key = gigaam.MODELS[label]
        folder = gigaam.CACHE / key
        if folder.is_symlink() or gigaam.CACHE.is_symlink():
            raise ValueError('Invalid cache')
        if not gigaam.valid(folder, key):
            if key in gigaam.V4_PARTS:
                urls = {gigaam.model_base(key) + name: size
                        for name, _, size, local in gigaam.resources(gigaam.CACHE, key) if not local}
                source, extra = HF, 0
            else:
                urls = {gigaam.BASE + n: 0 for n in gigaam.files(key)
                        if not gigaam.verified(folder / n, gigaam.HASHES[n])}
                source = HF
                extra = sum(p.stat().st_size for p in folder.glob('*') if p.is_file() and not p.is_symlink())
            yield Group('stt_model', 'stt', label, source, urls,
                        lambda: gigaam.prepare(key, True, gigaam.CACHE, retain=True), extra)
    if cfg['tts'] and cfg['frontend_accent'] == 'ruaccent':
        rev, files = ru.validate(json.loads(ru.LOCK.read_text()))
        folder = ru.CACHE / 'small'
        urls = hf_files(folder, f'https://huggingface.co/{ru.REPO}/resolve/{rev}/', files)
        if urls or not ru.clean(folder):
            yield Group('frontend_accent', 'tts', 'RUAccent Small', HF, urls,
                        lambda: ru.prepare(ru.CACHE), sum(v['size'] for v in files.values()) - sum(urls.values()))
    for field, label, kind, opts in edge_options(cfg):
        repo, rev, files = edge.resources(kind, **opts)
        urls = hf_files(edge.CACHE / kind, f'https://huggingface.co/{repo}/resolve/{rev}/{kind}/', files)
        if urls:
            extra = sum(v['size'] for v in files.values()) - sum(urls.values()) if kind != 'tts' else 0
            yield Group(field, 'tts' if kind == 'tts' else 'conversation', label, HF, urls,
                        lambda k=kind, o=opts: edge.prepare(k, edge.CACHE, **o), extra)


def probe(url, expected):
    # Test the actual file, including its redirected download host. Never read a full model.
    request = urllib.request.Request(url, headers={'Range': 'bytes=0-0', 'Accept-Encoding': 'identity'})
    with urllib.request.urlopen(request, timeout=7) as reply:
        if not reply.url.startswith('https://') or reply.status not in (200, 206) or not reply.read(1):
            raise OSError('File unavailable')
        if reply.headers.get_content_type() == 'text/html':
            raise OSError('Unexpected HTML')
        length = (reply.headers.get('Content-Range', '').split('/')[-1] if reply.status == 206
                  else reply.headers.get('Content-Length', ''))
        size = int(length) if length.isdigit() else expected
        if not size or expected and size != expected:
            raise OSError('Size unavailable or incorrect')
        return size


def revert(cfg, old, group):
    fields = [group.field]
    if not old[group.service] and group.service == 'stt':
        fields.append(group.service)
    if cfg[group.field] == old[group.field]:
        fields = [group.service]
    if all(cfg[k] == old[k] for k in fields):
        raise SettingsError(f'{group.label} · не удалось восстановить файлы модели. Проверьте подключение к интернету.')
    restored = {k: old[k] for k in fields}
    cfg.update(restored)
    return fields[-1], restored


def describe(groups):
    seen = set()
    rows = []
    for group in groups:
        size = sum(n for url, n in group.urls.items() if url not in seen)
        seen.update(group.urls)
        if size:
            rows.append(dict(name=group.label, size=size))
    return rows


def space(groups):
    required = sum(row['size'] for row in describe(groups)) + max((g.extra for g in groups), default=0)
    if required and shutil.disk_usage(DATA).free < required + 1024**2:
        raise SettingsError(f'Недостаточно места для загрузки и распаковки. Требуется около {required // 1000000 + 2} МБ.')


def plan(cfg, old):
    """Replan after each rollback, including dependencies of the restored option."""
    checked = {}
    warnings, restored = [], {}
    while True:
        pending = list(groups(cfg))
        todo = {url: size for g in pending for url, size in g.urls.items() if url not in checked}
        if todo:
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                tasks = {url: pool.submit(probe, url, size) for url, size in todo.items()}
                for url, task in tasks.items():
                    checked[url] = None if task.exception() else task.result()
        failed = next((g for g in pending if any(not checked[url] for url in g.urls)), None)
        if not failed:
            for g in pending:
                g.urls = {url: checked[url] for url in g.urls}
            space(pending)
            return pending, warnings, restored
        field, reset = revert(cfg, old, failed)
        restored.update(reset)
        warnings.append(dict(name=failed.label, field=field))


def install(pending, notify):
    space(pending)
    sizes = {url: size for g in pending for url, size in g.urls.items()}
    received = {}
    total = sum(sizes.values())
    for group in pending:
        def update(url, count):
            if url not in sizes:
                raise SettingsError('Состав загрузки изменился. Повторите сохранение.')
            received[url] = min(count, sizes[url])
            notify(group.label, sum(received.values()), total)
        handle = transfer.set(update)
        try:
            notify(group.label, sum(received.values()), total)
            group.install()
            received.update(group.urls)
        except Exception as exc:
            print('Pulsar · загрузка не завершена', group.label, type(exc).__name__, flush=True)
            return group
        finally:
            transfer.reset(handle)
    return None


def cache_size():
    # GigaAM variants can share hard links. Count real copies separately,
    # even when their names, sizes or contents happen to be identical.
    seen = set()
    total = 0
    for root in (gigaam.CACHE, edge.CACHE, ru.CACHE):
        if root.is_symlink():
            continue
        for path in root.rglob('*'):
            if path.name.startswith('.') or (root == edge.CACHE and path.parent == root / 'scenes'):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue  # The installer may have renamed or pruned the file.
            if not stat.S_ISREG(info.st_mode):
                continue
            key = (info.st_dev, info.st_ino)
            if info.st_ino and key in seen:
                continue
            seen.add(key)
            total += info.st_size
    return total


def prune(root, keep):
    if not root.is_dir() or root.is_symlink():
        return
    for p in sorted(root.rglob('*'), reverse=True):
        if p.is_symlink():
            p.unlink()
        elif p.is_dir():
            if not any(p.iterdir()):
                p.rmdir()
        elif p.relative_to(root).as_posix() not in keep:
            p.unlink()


def cleanup(cfg, *, startup=False):
    """Run after request drain. Only prune application-owned cache trees."""
    keep = cfg['keep_models']
    if not keep or startup:
        root = gigaam.CACHE
        if root.is_dir() and not root.is_symlink():
            selected = gigaam.MODELS[cfg['stt_model']] if cfg['stt'] else None
            for folder in root.iterdir():
                key = folder.name
                if folder.is_symlink() or key not in gigaam.MODELS.values():
                    gigaam.remove(folder)
                elif key == selected or (keep and gigaam.valid(folder, key)):
                    prune(folder, set(gigaam.files(key)))
                else:
                    gigaam.remove(folder)
        allowed = {'tts': set(), 'function_calling': set()}
        if keep:
            for kind in allowed:
                _, _, files = edge.resources(kind, text_only=kind == "tts")
                allowed[kind].update(files)
        else:
            for _, _, kind, opts in edge_options(cfg):
                allowed[kind].update(edge.resources(kind, **opts)[2])
        if not edge.CACHE.is_symlink():
            if not cfg['conversation'] and not keep:
                prune(edge.CACHE / 'scenes', set())
            for kind, names in allowed.items():
                root = edge.CACHE / kind
                if startup and keep and root.is_dir() and not root.is_symlink():
                    # Keep only verified files of the pinned version, including shared text assets.
                    files = edge.spec(kind)[2]
                    names = {n for n in names if edge.check(root, {n: files[n]})}
                prune(root, names)
            if startup:
                for p in edge.CACHE.glob('.function_calling-*'):
                    gigaam.remove(p)
                prune(edge.CACHE / 'tts-frontend', set())
        if not ru.CACHE.is_symlink():
            small = keep or (cfg['tts'] and cfg['frontend_accent'] == 'ruaccent')
            root = ru.CACHE / 'small'
            if startup and keep and root.is_dir() and not root.is_symlink():
                files = ru.validate(json.loads(ru.LOCK.read_text()))[1]
                small = edge.check(root, files)
            prune(root, ru.FILES if small else set())
            if startup:
                for p in ru.CACHE.glob('tmp*'):
                    gigaam.remove(p)


def migrate_bundled():
    """Remove obsolete app-owned downloads even if an optional service is offline."""
    if not edge.CACHE.is_symlink():
        old = edge.CACHE / 'tts-frontend'
        target = edge.CACHE / 'tts'
        if old.is_dir() and not old.is_symlink() and not target.is_symlink():
            for name, info in edge.resources('tts', text_only=True)[2].items():
                if edge.check(old, {name: info}) and not edge.check(target, {name: info}):
                    dest = target / name
                    if any(d.is_symlink() for d in dest.parents if d.is_relative_to(target)):
                        continue
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    (old / name).replace(dest)
        for folder in (old, target):
            if folder.is_symlink():
                continue
            for name in edge.resources('tts', acoustic_only=True)[2]:
                path = folder / name
                if any(d.is_symlink() for d in path.parents if d.is_relative_to(folder)):
                    continue
                for item in (path, path.with_suffix(path.suffix + '.part')):
                    if item.is_file() and not item.is_symlink():
                        item.unlink()
    legacy = DATA / 'assets-v1'
    if legacy.is_dir() and not legacy.is_symlink():
        for p in legacy.glob('pulsar-alisa-*.tar.gz'):
            if p.is_file() and not p.is_symlink():
                p.unlink()
        source = legacy / 'sources' / 'mitrokun.tar.gz'
        if not source.parent.is_symlink() and not source.is_symlink() and source.is_file():
            source.unlink()
        objects = legacy / 'objects'
        if objects.is_dir() and not objects.is_symlink():
            for p in objects.iterdir():
                if re.fullmatch('[a-f0-9]{64}', p.name) and not p.is_symlink() and p.is_file():
                    p.unlink()
