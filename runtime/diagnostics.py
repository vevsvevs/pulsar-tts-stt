"""Bounded per-request telemetry. Never format exceptions, HA data or Wyoming events."""
import asyncio
import contextlib
import contextvars
import itertools
import json
import math
import textwrap
import os
import re
import signal
import threading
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
TTS_TEXT = False
FRONTEND = ()
_SECRETS = ()
LABELS = {'tts': 'TTS', 'stt': 'STT', 'conversation': 'Conversation', 'warm': 'Прогрев'}
HA_CODES = {'HA_CONNECT', 'HA_AUTH', 'HA_DENIED', 'HA_TIMEOUT', 'HA_UNSUPPORTED', 'HA_REQUEST', 'HA_REPLY'}
NATIVE = {71: 'ALLOC', 72: 'CPU', 73: 'MCP_TIMEOUT', 74: 'TURN_TIMEOUT', 75: 'GRAPH_TIMEOUT'}


def block(label, lines):
    # Emit one compact, indented block. Avoid ANSI and terminal-only formatting.
    prefix = '  '
    out = []
    for line in lines:
        if not line:
            continue
        lead = prefix if out else f'[{label}] '
        if len(lead) + len(line) > 50 and not out:
            out.append(lead.rstrip())
            lead = prefix
        for part in textwrap.wrap(line, 50-len(lead), break_on_hyphens=False):
            out.append(lead + part)
            lead = prefix
    if out:
        try:
            print('\n'.join(out), flush=True)
        except (OSError, ValueError):
            pass


def emit(line):
    block('Pulsar TTS/STT', [line.replace(' · ', '  ')])


def ms(seconds):
    return f'{round(seconds*1000)} мс'


def duration(seconds):
    return ms(seconds) if seconds < 1 else f'{seconds:.2f} с'


def configure(cfg, startup=False, supervisor_token=None):
    global DETAIL, DIALOGUE, TTS_TEXT, FRONTEND, _SECRETS
    old = DETAIL, DIALOGUE, TTS_TEXT
    TTS_TEXT = cfg.get('log_tts_text') is True
    FRONTEND = cfg.get('frontend_profile', 'gigaedge')
    DETAIL = cfg.get('diagnostics') is True
    DIALOGUE = cfg.get('log_dialogues') is True
    _SECRETS = tuple(token for token in (cfg.get('ha_token'), supervisor_token, os.getenv('SUPERVISOR_TOKEN'),
                                       os.getenv('PULSAR_HA_TOKEN')) if isinstance(token, str) and token) if (DIALOGUE or TTS_TEXT) else ()
    if startup:
        version = '?'
        with contextlib.suppress(OSError, IndexError):
            text = Path('/usr/share/doc/pulsar-tts-stt/config.yaml').read_text()
            version = re.findall(r'(?m)^version: "([0-9.]+)"', text)[0]
        if os.getenv('PULSAR_CHANNEL') == 'dev':
            version += '  Dev'
            # The base image revision can predate the locally rebuilt code.
            with contextlib.suppress(OSError, UnicodeError):
                revision = Path('/app/.dev-revision').read_text(encoding='ascii').strip()
                if re.fullmatch('[a-f0-9]{8,64}', revision):
                    version += '  ' + revision[:8]
        elif os.getenv('PULSAR_DIAGNOSTIC_BUILD') == '1':
            version += '  диагностика'
        block('Pulsar TTS/STT', [version, f'{os.uname().machine}  потоков CPU {thread_limit()}', resources()])
    if startup or old != (DETAIL, DIALOGUE, TTS_TEXT):
        block('Диагностика', ['подробно' if DETAIL else 'только отклонения',
                              'Диалоги ' + ('ВКЛ' if DIALOGUE else 'выкл') +
                              '   Текст TTS ' + ('ВКЛ' if TTS_TEXT else 'выкл')])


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
    limit = '/' + mib('limit_bytes') if info.get('limit_bytes') is not None else ''
    parts = [f"RAM {mib('usage_bytes')}{limit} МиБ"] if info.get('usage_bytes') is not None else []
    kills = info.get('oom_kills')
    if kills is not None and oom is not None and kills > oom:
        parts.append(f'OOM-kill в контейнере за запрос={max(0, kills-oom)}')
    end = cpu_wait()
    if throttled is not None and end is not None and end > throttled:
        parts.append(f'CPU ограничен {(end-throttled)//1000} мс')
    return '  '.join(parts)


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
    if trace and trace.dialogue and DIALOGUE and isinstance(text, str):
        block(trace.prefix, [role + ' ' + quoted(redact(text))])


def redact(text):
    for secret in _SECRETS:
        text = text.replace(secret, '[скрыто]')
    text = re.sub(r'(?i)\b(bearer|token|password|пароль)[:= ]+\S+', '[скрыто]', text)
    return text


def quoted(text):
    sample = ''.join(c if c.isprintable() else ' ' for c in text[:2048])
    return json.dumps(sample + ('…' if len(text)>2048 else ''), ensure_ascii=False)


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


class _ModelTime:
    """Exclude the union of HA calls made by the SDK's HTTP threads."""
    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.waited = self.seconds = 0.

    @contextlib.contextmanager
    def waiting(self):
        with self.lock:
            if not self.active:
                self.since = time.monotonic()
            self.active += 1
        try:
            yield
        finally:
            with self.lock:
                self.active -= 1
                if not self.active:
                    self.waited += time.monotonic() - self.since

    def finish(self, start):
        with self.lock:
            end = time.monotonic()
            wait = self.waited + (end - self.since if self.active else 0.)
            self.seconds = max(0., end - start - wait)
            return wait


def ha_wait(api):
    timer = getattr(api, 'model_timer', None)
    return timer.waiting() if isinstance(timer, _ModelTime) else contextlib.nullcontext()


@contextlib.contextmanager
def model_phase(name, limit=None, *, api=None):
    # One worker owns this session and serializes model operations. The
    # adapter has separate HTTP threads, including before a dialogue exists.
    timer = _ModelTime()
    with phase(name, limit, timer=timer):
        if api is not None:
            api.model_timer = timer
        try:
            yield timer
        finally:
            if api is not None:
                api.model_timer = None


@contextlib.contextmanager
def phase(name, limit=None, *, timer=None):
    trace = current()
    if trace is None and timer is None:
        yield
        return
    if trace:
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
        if timer is not None:
            wait = timer.finish(start)
            if trace and wait:
                trace.add('ожидание HA · ' + name, wait)
        if trace:
            trace.add(name, timer.seconds if timer is not None else time.monotonic() - start)
            trace.stage = previous


class Repeats:
    """Compare adjacent 60–400 ms runs of 10 ms PCM fingerprints. Ignore silence."""
    def __init__(self):
        self.tail = bytearray()
        self.blocks = deque(maxlen=80)
        self.longest = self.quiet = self.max_quiet = self.elapsed = self.quiet_at = 0

    def feed(self, pcm, rate):
        size = rate // 100 * 2
        if size < 2:
            return
        self.tail.extend(pcm)
        stop = len(self.tail) // size * size
        for offset in range(0, stop, size):
            block = self.tail[offset:offset+size]
            active = any(abs(x) > 160 for x in memoryview(block).cast('h')[::8])
            self.elapsed += 10
            self.quiet = 0 if active else self.quiet + 10
            if self.quiet > self.max_quiet:
                self.max_quiet = self.quiet
                self.quiet_at = self.elapsed - self.quiet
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
        self.tts_text, self.frontend = TTS_TEXT, FRONTEND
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
        self.streaming = False
        self.dispatched = self.input_at = None
        self.deficit = self.gap_at = 0.
        self.processed = self.letters = self.pieces = 0
        self.unexpanded_digits = False
        self.stats = {}
        self.samples = []
        self.remaining = 2048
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
            block(self.prefix, [f'MCP {self.tools}   {self.fields["последний MCP"]}'])

    def audio_chunk(self, pcm):
        now = time.monotonic()
        if self.last is not None:
            if now - self.last > self.gap:
                self.gap, self.gap_at = now - self.last, self.audio
            # Minimum prebuffer for uninterrupted playback at the gateway.
            self.deficit = max(self.deficit, now - self.first - self.audio)
        self.first = self.first or now
        self.last = now
        self.audio += len(pcm) / (self.rate * 2)
        self.chunks += 1
        if self.detector is not None:
            self.detector.feed(pcm, self.rate)

    def want_text(self):
        return self.kind == 'tts' and self.tts_text and TTS_TEXT and self.remaining > 0

    def prepared(self, original, normalized, marked):
        self.pieces += 1
        self.processed += len(marked.replace('\u0301', ''))
        self.letters += sum(c.isalpha() for c in marked)
        self.unexpanded_digits = self.unexpanded_digits or any(c.isdigit() for c in marked)
        if not self.want_text():
            return
        if any(redact(t) != t for t in (original, normalized, marked)):
            # Normalization can spell out or split a secret. Suppress every
            # representation of the phrase if any one contains a credential.
            self.samples.append('Текст скрыт')
            self.remaining = 0
            return
        label = f' {self.pieces}' if self.streaming else ''
        for title, text in (('Вход', original), ('Норма', normalized), ('В TTS', marked)):
            if not text or not self.remaining or (title == 'Норма' and text in (original, marked)):
                continue
            n = min(len(text), 600, self.remaining)
            self.samples.append(f'{title}{label} ' + quoted(text[:n] + ('…' if len(text)>n else '')))
            self.remaining -= n
        if not self.remaining:
            self.samples.append('Достигнут лимит текста')

    def worker_stats(self, values):
        if not isinstance(values, dict):
            return
        for key in ('rate', 'samples', 'convert', 'raw_gap', 'first', 'synth_started', 'synth', 'segments',
                    'slowest', 'slowest_id', 'stretch', 'stretch_id', 'raw_seconds',
                    'recognition', 'parts', 'longest', 'stt_load_wait', 'stt_queue'):
            value = values.get(key)
            if type(value) in (float, int) and 0 <= value < 1e12 and math.isfinite(value):
                self.stats[key] = value

    def speech_lines(self, fields, times):
        data = self.stats
        voice = fields.pop('голос', 'TTS').replace(' · ', ' ')
        lines = [voice + ('   поток' if self.streaming else '   фраза')]
        for key, title in (('frontend', 'Текстовый сервис'), ('tts', 'Голосовой сервис')):
            wait = times.pop(key + ' очередь', 0)
            if wait >= .005:
                lines.append(f'{title}, очередь  {ms(wait)}')
            value = times.pop(key + ' подключение', 0)
            if value >= .005:
                lines.append(f'{title}  {ms(value)}')
                if value > .6:
                    self.warnings.append('долгое подключение к ' + ('обработчику текста' if key == 'frontend' else 'TTS'))
        if self.frontend and self.pieces:
            from frontend_pipeline import resolve
            giga = 'GigaEdge' in voice
            profile = resolve(self.frontend, giga)
            name = {'ruaccent':'Mitrokun · RUAccent', 'silero':'Mitrokun · Silero',
                    'gigaedge':'GigaEdge SDK'}.get(profile, '—')
            lines.append('Профиль  ' + name)
            conversion = sum(times.pop(k, 0) for k in ('нормализация','иностранные слова','ударения'))
            if conversion:
                lines.append('Обработка профилем  ' + ms(conversion))
        if self.tts_text and TTS_TEXT:
            lines.extend(self.samples)
        if self.processed:
            lines.append(f'Знаков {self.chars} → {self.processed}   букв {self.letters}')
        if self.input_at:
            lines.append('Первое чтение текста  ' + ms(self.input_at - self.started))
            if self.text_ready and self.text_ready-self.input_at > .01:
                lines.append('Сбор первой фразы  ' + ms(self.text_ready - self.input_at))
        if self.dispatched:
            lines.append('До отправки в TTS  ' + ms(self.dispatched - self.started))
        if 'подготовка текста' in times:
            total = times.pop('подготовка текста')
            lines.append('Подготовка текста всего  ' + ms(total))
            conversion = sum(self.times.get(k, 0) for k in ('нормализация','иностранные слова','ударения'))
            if conversion > .5:
                self.warnings.append('долгая обработка текста')
            elif self.times.get('frontend очередь', 0) > .5:
                self.warnings.append('ожидание текстового сервиса')
            elif total > .6 and self.times.get('frontend подключение', 0) < .5:
                self.warnings.append('задержка подготовки текста')
        if not self.first:
            if self.chars and not self.failure:
                self.warnings.append('нет звука')
            return lines
        if self.dispatched and self.dispatched <= data.get('first', 0) <= self.first:
            start = data.get('synth_started', 0)
            if self.dispatched <= start <= data['first']:
                lines.append('До начала синтеза после отправки  ' + ms(start-self.dispatched))
                lines.append('Синтез до первого PCM  ' + ms(data['first']-start))
            else:
                lines.append('От отправки до PCM  ' + ms(data['first']-self.dispatched))
            if self.first-data['first'] > .01:
                lines.append('От PCM до выдачи  ' + ms(self.first-data['first']))
        lines.append('Первый звук, всего  ' + ms(self.first-self.started))
        if self.first - (self.text_ready or self.started) > 2:
            self.warnings.append('задержка первого звука')
        if data.get('samples') and data.get('rate'):
            native = data['samples']/data['rate']
            lines.append(f"Звук {native:.2f} → {self.audio:.2f} с")
            if abs(native-self.audio) > .05:
                self.warnings.append('изменилась длина аудио')
            if data.get('synth'):
                rtf = data['synth']/native
                lines.append(f"Синтез {duration(data['synth'])}   RTF {rtf:.2f}")
                if data.get('segments', 0) > 1:
                    lines.append(f"Из {data['segments']} частей пик RTF {data['slowest']:.2f} в №{data['slowest_id']}")
                if rtf > 1 or data.get('slowest', 0) > 1:
                    self.warnings.append('синтез медленнее воспроизведения')
            if self.rate != data['rate']:
                lines.append(f"Пересчёт {data['rate']} → {self.rate} Гц  {ms(data.get('convert', 0))}")
        else:
            lines.append(f'Звук {self.audio:.2f} с   {self.rate} Гц')
        # Native GigaEdge expands clock times, measurements and other numbers
        # after this point. Both estimates use the unexpanded text length.
        estimate_length = not (self.unexpanded_digits and 'GigaEdge' in voice)
        if estimate_length and (self.audio > max(1.8, .25*(self.letters or self.processed or self.chars))
                                or data.get('stretch', 0) > 1):
            self.warnings.append('возможно растягивание')
            if data.get('stretch', 0) > 1 and data.get('segments', 0)>1:
                lines.append(f"Проверить часть №{data['stretch_id']}  {data['raw_seconds']:.2f} с")
        if self.processed > max(20, self.chars * 2):
            self.warnings.append('текст заметно расширился')
        if self.text_ready and self.audio:
            lines.append(f'Выдача {self.chunks} бл.   RTF {(self.last-self.text_ready)/self.audio:.2f}')
        if self.gap or data.get('raw_gap'):
            raw_gap = ms(data['raw_gap']) if data.get('raw_gap') else '—'
            lines.append(f'Интервалы PCM / выход  {raw_gap} / {ms(self.gap)}')
            if self.gap > .25:
                lines.append(f'Пик интервала на {self.gap_at:.2f} с')
        if self.deficit > .02:
            lines.append('Нужный буфер  ' + ms(self.deficit))
        if self.deficit > .15:
            self.warnings.append('риск паузы при выдаче')
        if self.gap > .5:
            self.warnings.append('пауза в потоке')
        if self.write_wait > .5:
            self.warnings.append('медленная передача клиенту')
        if self.write_wait > .001:
            lines.append('Отправка клиенту  ' + ms(self.write_wait))
        if self.detector:
            if self.detector.longest:
                self.warnings.append(f'возможный повтор PCM {self.detector.longest} мс')
            if self.detector.max_quiet >= 300:
                lines.append(f'Тихий участок {self.detector.max_quiet} мс с {self.detector.quiet_at/1000:.2f} с')
        return lines

    def finish(self):
        end = time.monotonic()
        elapsed = end - self.started
        lines = []
        details, times = self.fields.copy(), self.times.copy()
        if self.kind == 'conversation':
            lines.append(f'Вызовов MCP {self.tools}   ошибок {self.errors}')
            if elapsed > 5:
                self.warnings.append('долгий ответ')
        if self.kind == 'stt' and self.input_done:
            times['после записи'] = end-self.input_done
            if self.stats.get('longest', 0) > 2:
                self.warnings.append('медленное распознавание')
            elif end-self.input_done > 2:
                self.warnings.append('долгое ожидание после записи')
            for key, label in (('stt_load_wait', 'ожидание загрузки STT'),
                               ('stt_queue', 'очередь распознавания')):
                if key in self.stats:
                    times[label] = self.stats[key]
            if self.stats.get('parts') and self.audio:
                seconds = self.stats['recognition']
                lines.append(f'Распознавание {ms(seconds)}   RTF {seconds/self.audio:.2f}')
                if self.stats['parts'] > 1:
                    lines.append(f"Фрагментов {self.stats['parts']}   макс. {ms(self.stats['longest'])}")
        if self.kind == 'tts':
            lines.extend(self.speech_lines(details, times))
        if self.times.get('очередь', 0) > 1:
            self.warnings.append('ожидание очереди')
        if not (self.detail or self.failure or self.warnings or self.errors or self.kind == 'warm'
                or (self.samples and TTS_TEXT)):
            return
        state = self.failure or ('проверить' if self.warnings or self.errors else 'готово')
        header = f'{state}   {duration(elapsed)}'
        summary = [header, *('! ' + warning for warning in self.warnings)]
        if 'прогрев' in details:
            details['прогрев'] = {'running': 'идёт', 'complete': 'готов', 'partial': 'частично',
                                  'error': 'ошибка'}.get(details['прогрев'], 'ожидание')
        for key in ('этап', 'тайм-аут', 'байт', 'сигнал', 'движок', 'exit', 'модель'):
            if key in details:
                summary.append(f'{key.capitalize()}  {details.pop(key)}')
        if self.times.get('очередь', 0) >= .001:
            summary.append('Очередь  ' + ms(self.times['очередь']))
        for key, value in details.items():
            if key.endswith(' запуск'):
                continue
            summary.append(f'{key[0].upper()+key[1:]}  {value}')
        summary.extend(lines)
        for key, value in times.items():
            if key == 'очередь' or (value < .001 and not self.failure):
                continue
            summary.append(f'{key[0].upper()+key[1:]}  {ms(value)}')
        summary.append(resources(self.oom, self.throttled))
        block(self.prefix, summary)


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
