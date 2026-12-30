"""Plan missing files from the same pinned catalogs used by the installers."""
import concurrent.futures
import contextvars
import os
import re
import secrets
import shutil
import stat
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import gigaam
import graph_cache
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
            print('Pulsar TTS/STT · загрузка не завершена', group.label, type(exc).__name__, flush=True)
            return group
        finally:
            transfer.reset(handle)
    return None


def start_cache_session():
    """Only the app entrypoint rotates the identity inherited by all workers."""
    from scene_store import OWNED

    # Invalidate even a complete, undamaged cache we cannot remove from disk.
    os.environ['PULSAR_CACHE_SESSION'] = secrets.token_hex(16)
    for family in ('alisa', 'gigaedge'):
        try:
            names = {'alisa.onnx'} if family == 'alisa' else {
                Path(name).name for name in edge.spec('tts')[2]
                if name.startswith('model/models/') and name.endswith('.onnx')}
            graph_cache.discard_exports(graph_cache.ROOT, family, names, startup=True)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print('Pulsar TTS/STT · не удалось очистить графы ONNX', family, type(exc).__name__, flush=True)
    root = edge.CACHE / 'scenes'
    try:
        if any(p.is_symlink() for p in reversed(root.parents)) or root.is_symlink() or not root.is_dir():
            return
        for path in root.iterdir():
            if OWNED.fullmatch(path.name) and stat.S_ISREG(path.lstat().st_mode):
                path.unlink()
    except OSError as exc:
        print('Pulsar Conversation · не удалось очистить кэш KV', type(exc).__name__, flush=True)


def cache_size():
    return _cache_size((gigaam.CACHE, edge.CACHE, ru.CACHE, graph_cache.ROOT))


def stt_cache_size():
    return _cache_size((gigaam.CACHE,))


def _cache_size(roots):
    # GigaAM variants can share hard links. Count real copies separately,
    # even when their names, sizes or contents happen to be identical.
    seen = set()
    total = 0
    for root in roots:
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
    """Prune unused STT models only. Graph and KV lifetimes are independent."""
    keep = cfg['keep_models']
    root = gigaam.CACHE
    if (keep and not startup) or root.is_symlink() or not root.is_dir():
        return
    selected = gigaam.MODELS[cfg['stt_model']] if cfg['stt'] else None
    for folder in root.iterdir():
        key = folder.name
        if folder.is_symlink() or key not in gigaam.MODELS.values():
            gigaam.remove(folder)
        elif key == selected or (keep and gigaam.valid(folder, key)):
            prune(folder, set(gigaam.files(key)))
        else:
            gigaam.remove(folder)


def _retire_conversation():
    """Verify the replacement once, on upgrade. Preserve snapshots and unknown files."""
    legacy = edge.CACHE / 'function_calling'
    if legacy.is_symlink() or not legacy.is_dir():
        return
    files = edge.spec('function_calling')[2]
    owned = [p for p in legacy.rglob('*') if p.relative_to(legacy).as_posix() in files
             and not p.is_symlink() and p.is_file()]
    if not owned or not edge.check(edge.CONVERSATION, files):
        return
    for p in owned:
        p.unlink()
    for folder in (legacy / 'model', legacy):
        if not folder.is_symlink() and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def migrate_bundled():
    """Remove obsolete app-owned downloads even if an optional service is offline."""
    if not edge.CACHE.is_symlink():
        for name in ('tts-frontend', 'tts'):
            prune(edge.CACHE / name, set())
        _retire_conversation()
        for p in edge.CACHE.glob('.function_calling-*'):
            gigaam.remove(p)
    if not ru.CACHE.is_symlink():
        prune(ru.CACHE / 'small', set())
        for p in ru.CACHE.glob('tmp*'):
            gigaam.remove(p)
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
