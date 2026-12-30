"""Disk snapshots of the SDK's system + scene prefix. Never persist a dialogue."""
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import stat
import tempfile
import time
import diagnostics
from pathlib import Path

import gigaedge_models as models

LOG = logging.getLogger('pulsar.conversation')
# Same two SHA-256 digests and upper bound as native/gigaedge/scene.inc.
MAX_BYTES = 12 * 1024**2
OWNED = re.compile(r'[a-f0-9]{64}\.kv|\.scene-[a-z0-9_]+\.tmp')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def engine_id():
    import gigaedge_conversation as agent
    binary = Path(agent.BINARY)
    libs = Path('/usr/local/lib/pulsar-llm/SHA256SUMS')
    if not libs.exists():
        libs = binary.parent / 'llm/SHA256SUMS'
    with binary.open('rb') as f:
        bridge = hashlib.file_digest(f, 'sha256').hexdigest()
    return digest(('scene-v1', platform.machine(), models.spec('function_calling'),
                   bridge, agent.CORE.read_text(), libs.read_text() if libs.exists() else ''))


async def disk_io(func, *args):
    # The descriptor and cache directory must not be closed or handed to a
    # replacement worker while an executor thread is still using them.
    started = time.monotonic()
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await task
        raise
    finally:
        if diagnostics.current():
            diagnostics.current().add('диск KV', time.monotonic()-started)


def valid(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600
            and 64 < info.st_size <= MAX_BYTES)


class Scenes:
    """Keep only filenames (derived from keys) and sizes between loads."""

    def __init__(self, root, origin, pronoun):
        self.root = Path(root)
        self.scope = (origin, pronoun)
        self.engine = self.generation = None
        self.sizes = {}

    def path(self, key):
        return self.root / (digest((self.generation, key)) + '.kv')

    def _directory(self):
        if any(p.is_symlink() for p in reversed(self.root.parents)):
            raise OSError('Invalid cache parent')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise OSError('Invalid cache directory')

    def _scan(self, layout, keys):
        # Only metadata at startup. The SDK checks the exact token prefix and
        # payload checksum before restoring the selected sequence.
        self._directory()
        if not self.engine:
            self.engine = engine_id()
        self.generation = digest((os.getenv('PULSAR_CACHE_SESSION'), self.engine, self.scope, layout))
        names = {self.path(key).name: key for key in keys}
        sizes = {}
        for path in self.root.iterdir():
            if not OWNED.fullmatch(path.name):
                continue
            with contextlib.suppress(FileNotFoundError):
                info = path.lstat()
                if path.name in names and valid(info):
                    sizes[names[path.name]] = info.st_size
                elif not stat.S_ISDIR(info.st_mode):
                    path.unlink()
        return sizes

    async def index(self, layout, keys):
        self.generation = None
        self.sizes = {}
        try:
            self.sizes = await disk_io(self._scan, layout, keys)
        except OSError as exc:
            self.generation = None
            LOG.warning('Pulsar Conversation · кэш на диске недоступен (%s)', type(exc).__name__)

    def _read(self, key, scratch):
        self._directory()
        fd = os.open(self.path(key), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as src:
            info = os.fstat(fd)
            if not valid(info):
                raise OSError('Invalid snapshot')
            remaining = info.st_size
            while remaining:
                chunk = src.read(min(remaining, 256 * 1024))
                if not chunk:
                    raise OSError('Short snapshot')
                scratch.write(chunk)
                remaining -= len(chunk)
            scratch.flush()

    def _publish(self, key, scratch):
        size = os.fstat(scratch.fileno()).st_size
        if not 64 < size <= MAX_BYTES:
            raise OSError('Invalid scene size')
        self._directory()
        scratch.seek(0)
        fd, name = tempfile.mkstemp(dir=self.root, prefix='.scene-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'wb') as out:
                os.fchmod(fd, 0o600)
                shutil.copyfileobj(scratch, out, length=256 * 1024)
                out.flush()
                if out.tell() != size:
                    raise OSError('Incomplete scene')
                os.fsync(fd)
            os.replace(name, self.path(key))
            directory = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name)
        return size

    async def warm(self, backend, key):
        # Only an unlinked, private descriptor can cross the SDK boundary.
        # It is a temporary transfer buffer for this key, never a RAM cache.
        if self.generation is None:
            return await backend.warm(*key, None)
        try:
            scratch = os.fdopen(os.memfd_create('pulsar-transfer', os.MFD_CLOEXEC), 'w+b')
        except (AttributeError, OSError):
            return await backend.warm(*key, None)
        with scratch:
            try:
                os.fchmod(scratch.fileno(), 0o600)
                if key in self.sizes:
                    await disk_io(self._read, key, scratch)
            except OSError:
                diagnostics.emit('KV · не удалось прочитать снимок, повторный прогрев')
                self.sizes.pop(key, None)
                scratch.seek(0)
                scratch.truncate()
            result = await backend.warm(*key, scratch.fileno())
            if result != 1:
                self.sizes.pop(key, None)
            if result == 2:
                try:
                    self.sizes[key] = await disk_io(self._publish, key, scratch)
                except OSError as exc:
                    LOG.warning('Pulsar Conversation · снимок не сохранён (%s)', type(exc).__name__)
                    return 3
            return result
