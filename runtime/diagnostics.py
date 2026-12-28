"""Bounded per-request telemetry. Never format exceptions, HA data or Wyoming events."""
import asyncio
import contextlib
import contextvars
import itertools
import json
import os
import re
import signal
import time
import zlib
from collections import deque
from pathlib import Path

import memory
from cpu_limits import thread_limit

_CURRENT = contextvars.ContextVar('pulsar_trace', default=None)
_IDS = itertools.count(1)
DETAIL = False
DIALOGUE = False
_SECRETS = ()
LABELS = {'tts': 'TTS', 'stt': 'STT', 'conversation': 'Conversation', 'warm': 'Прогрев'}
HA_CODES = {'HA_CONNECT', 'HA_AUTH', 'HA_DENIED', 'HA_TIMEOUT', 'HA_UNSUPPORTED', 'HA_REQUEST', 'HA_REPLY'}
NATIVE = {71: 'ALLOC', 72: 'CPU', 73: 'MCP_TIMEOUT', 74: 'TURN_TIMEOUT', 75: 'GRAPH_TIMEOUT'}


def emit(line):
    try:
        print('Pulsar · ' + line, flush=True)
    except (OSError, ValueError):
        pass


def configure(cfg, startup=False, supervisor_token=None):
    global DETAIL, DIALOGUE, _SECRETS
    old = DETAIL, DIALOGUE
    DETAIL = cfg.get('diagnostics') is True
    DIALOGUE = cfg.get('log_dialogues') is True
    _SECRETS = tuple(token for token in (cfg.get('ha_token'), supervisor_token, os.getenv('SUPERVISOR_TOKEN'),
                                       os.getenv('PULSAR_HA_TOKEN')) if isinstance(token, str) and token) if DIALOGUE else ()
    if startup:
        version = '?'
        with contextlib.suppress(OSError, IndexError):
            text = Path('/usr/share/doc/pulsar-tts-stt/config.yaml').read_text()
            version = re.findall(r'(?m)^version: "([0-9.]+)"', text)[0]
        emit(f'{version} · {os.uname().machine} · доступно потоков CPU={thread_limit()} · {resources()}')
    if startup or old != (DETAIL, DIALOGUE):
        emit('Диагностика · подробный журнал=' + ('да' if DETAIL else 'нет') +
             ' · запись диалогов=' + ('ВКЛЮЧЕНА' if DIALOGUE else 'нет'))


_stamp = None
_worker_detail = False


def worker_detail():
    """Workers follow live setting changes without restarting a loaded model."""
    global _stamp, _worker_detail
    try:
        from settings import CONFIG, LEGACY, read
        path = CONFIG if CONFIG.is_file() else LEGACY
        stamp = (path, path.stat().st_mtime_ns)
        if stamp != _stamp:
            _worker_detail = read(path).get('diagnostics') is True
            _stamp = stamp
        return _worker_detail
    except Exception:
        return False


def cpu_wait():
    try:
        for line in Path('/sys/fs/cgroup/cpu.stat').read_text().splitlines():
            if line.startswith('throttled_usec '):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def resources(oom=None, throttled=None):
    info = memory.container()
    def mib(key):
        value = info.get(key)
        return str(round(value / 2**20)) if value is not None else '—'
    parts = [f"память={mib('usage_bytes')}/{mib('limit_bytes')} МиБ"]
    kills = info.get('oom_kills')
    if kills is not None and oom is not None:
        parts.append(f'OOM-kill в контейнере за запрос={max(0, kills-oom)}')
    end = cpu_wait()
    if throttled is not None and end is not None:
        parts.append(f'ограничение CPU={max(0, end-throttled)//1000} мс')
    return ' · '.join(parts)


def current():
    return _CURRENT.get()


@contextlib.contextmanager
def bind(trace):
    # Local MCP calls run in HTTP server threads, outside the asyncio task.
    token = _CURRENT.set(trace)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def field(name, value):
    trace = current()
    if trace is not None:
        trace.fields[name] = value


def dialogue(role, text):
    trace = current()
    if not (trace and trace.dialogue and DIALOGUE and isinstance(text, str)):
        return
    for secret in _SECRETS:
        text = text.replace(secret, '[скрыто]')
    text = re.sub(r'(?i)\b(bearer|token|password|пароль)[:= ]+\S+', '[скрыто]', text)
    # One line even for terminal controls, multiline input or bidi overrides.
    text = ''.join(c if c.isprintable() else ' ' for c in text[:2048])
    emit(f'{trace.prefix} · {role} · ' + json.dumps(text, ensure_ascii=False))


def code(exc):
    if isinstance(getattr(exc, 'code', None), str) and exc.code in HA_CODES:
        return exc.code
    if isinstance(exc, asyncio.IncompleteReadError):
        return 'TRUNCATED'
    if type(exc).__name__ == 'WebSocketTimeoutException':
        return 'HA_TIMEOUT'
    if isinstance(exc, TimeoutError):
        return 'TIMEOUT'
    if isinstance(exc, MemoryError):
        return 'ALLOC'
    if isinstance(exc, PermissionError):
        return 'ACCESS'
    if isinstance(exc, FileNotFoundError):
        return 'MISSING_FILE'
    if isinstance(exc, ConnectionError):
        return 'DISCONNECTED'
    if isinstance(exc, OSError):
        return 'IO'
    if isinstance(exc, ValueError):
        return 'INVALID'
    return 'FAILED'


def failure(exc, stage=None):
    trace = current()
    if trace and not trace.failure:
        trace.failure = code(exc)
        trace.fields['этап'] = stage or trace.stage
        if isinstance(exc, asyncio.IncompleteReadError):
            trace.fields['байт'] = f'{len(exc.partial)}/{exc.expected}'


def process_exit(status):
    if not isinstance(status, int):
        return
    field('exit', status)
    if status < 0:
        with contextlib.suppress(ValueError):
            field('сигнал', signal.Signals(-status).name)
    elif status in NATIVE:
        field('движок', NATIVE[status])


@contextlib.contextmanager
def phase(name, limit=None):
    trace = current()
    if trace is None:
        yield
        return
    previous, trace.stage = trace.stage, name
    start = time.monotonic()
    try:
        yield
    except Exception as exc:
        failure(exc, name)
        if limit and isinstance(exc, TimeoutError):
            field('тайм-аут', f'{limit} с')
        raise
    finally:
        trace.add(name, time.monotonic() - start)
        trace.stage = previous


class Repeats:
    """Compare adjacent 60–400 ms runs of 10 ms PCM fingerprints. Ignore silence."""
    def __init__(self):
        self.tail = bytearray()
        self.blocks = deque(maxlen=80)
        self.longest = 0

    def feed(self, pcm, rate):
        size = rate // 100 * 2
        if size < 2:
            return
        self.tail.extend(pcm)
        stop = len(self.tail) // size * size
        for offset in range(0, stop, size):
            block = self.tail[offset:offset+size]
            active = any(abs(x) > 160 for x in memoryview(block).cast('h')[::8])
            self.blocks.append(zlib.crc32(block) if active else None)
            if not active:
                continue
            for n in range(max(6, self.longest//10 + 1), len(self.blocks)//2 + 1):
                if self.blocks[-1] == self.blocks[-1-n]:
                    seq = list(self.blocks)
                    if seq[-n:] == seq[-2*n:-n] and seq[-n:].count(None) < n//2:
                        self.longest = 10*n
        del self.tail[:stop]


class Trace:
    def __init__(self, kind):
        self.kind = kind
        self.prefix = f'{LABELS[kind]} #{next(_IDS)}'
        self.detail, self.dialogue = DETAIL, DIALOGUE
        self.started = time.monotonic()
        self.oom = memory.container().get('oom_kills')
        self.throttled = cpu_wait()
        self.stage = 'очередь'
        self.fields, self.times, self.warnings = {}, {}, []
        self.failure = None
        self.tools = self.errors = 0
        self.first = self.last = self.input_done = self.text_ready = None
        self.audio = self.gap = self.write_wait = 0
        self.rate = 24000
        self.chars = self.chunks = 0
        self.detector = Repeats() if kind == 'tts' and self.detail else None

    def add(self, name, seconds):
        self.times[name] = self.times.get(name, 0) + seconds

    def tool(self, kind, outcome, duration):
        self.tools += 1
        self.errors += int(outcome != 'OK')
        self.add('MCP', duration)
        self.fields['последний MCP'] = f'{kind} {outcome} {round(duration*1000)} мс'
        if self.detail or outcome != 'OK' or duration > 1:
            emit(f'{self.prefix} · MCP #{self.tools} · {self.fields["последний MCP"]}')

    def audio_chunk(self, pcm):
        now = time.monotonic()
        if self.last is not None:
            self.gap = max(self.gap, now-self.last)
        self.first = self.first or now
        self.last = now
        self.audio += len(pcm) / (self.rate * 2)
        self.chunks += 1
        if self.detector is not None:
            self.detector.feed(pcm, self.rate)

    def finish(self):
        end = time.monotonic()
        elapsed = end - self.started
        if self.kind == 'conversation':
            self.fields['вызовов MCP'] = self.tools
            self.fields['ошибок MCP'] = self.errors
            if elapsed > 5:
                self.warnings.append('долгий ответ')
        if self.kind == 'stt' and self.input_done:
            self.add('после записи', end-self.input_done)
            if end-self.input_done > 2:
                self.warnings.append('медленное распознавание')
        if self.kind == 'tts' and not self.first and self.chars and not self.failure:
            self.warnings.append('нет звука')
        if self.kind == 'tts' and self.first:
            self.fields.update({'знаков': self.chars, 'блоков': self.chunks,
                                'звук': f'{self.audio:.2f} с', 'частота': self.rate})
            self.add('первый звук', self.first-self.started)
            self.add('макс. интервал', self.gap)
            self.add('отправка', self.write_wait)
            if self.text_ready and self.audio:
                self.fields['RTF выдачи'] = round((self.last-self.text_ready)/self.audio, 2)
                if self.first-self.text_ready > 2:
                    self.warnings.append('задержка первого звука')
            if self.write_wait > .5:
                self.warnings.append('медленная передача клиенту')
            if self.gap > .5:
                self.warnings.append('пауза в потоке')
            if self.audio > max(5, .25*self.chars):
                self.warnings.append('длинное аудио')
            if self.detector and self.detector.longest:
                self.warnings.append(f'возможный повтор PCM {self.detector.longest} мс')
        if self.times.get('очередь', 0) > 1:
            self.warnings.append('ожидание очереди')
        if not (self.detail or self.failure or self.warnings or self.errors or self.kind == 'warm'):
            return
        state = self.failure or ', '.join(self.warnings) or ('ошибка MCP' if self.errors else 'готово')
        parts = [self.prefix, state, f'всего={elapsed:.3f} с']
        parts.extend(f'{k}={v}' for k, v in self.fields.copy().items())
        parts.extend(f'{k}={round(v*1000)} мс' for k,v in self.times.copy().items())
        parts.append(resources(self.oom, self.throttled))
        emit(' · '.join(parts))


@contextlib.contextmanager
def request(kind):
    trace = Trace(kind)
    token = _CURRENT.set(trace)
    try:
        yield trace
    except asyncio.CancelledError:
        trace.failure = trace.failure or 'отменён'
        raise
    except Exception as exc:
        failure(exc)
        raise
    finally:
        _CURRENT.reset(token)
        try:
            trace.finish()
        except Exception:
            emit('Не удалось записать статистику запроса')
