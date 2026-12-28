"""One text service, independent of all acoustic workers; canonical NFC + acute."""
import asyncio
import json
import re
import struct
import time
import diagnostics
import unicodedata
from pathlib import Path

from experiment_frontend import Frontend, sdk_spelling, piper_spelling
from stress_fix_ru import fix, pre_mark

LIMIT = 64000
U32 = struct.Struct('<I')
# Optional timing trailer, only on the private socket for detailed traces.
MEASURE = 1 << 31
PREVIEW = 1 << 30
PREVIEW_BYTES = 8192
TIMES = struct.Struct('<3d')
_RUS = re.compile(r'[а-яёА-ЯЁ]')
_LAT = re.compile(r'[A-Za-z]')
_WORD = re.compile(r'[а-яёА-ЯЁ+]+')
_NUM = re.compile(r'\d+(?:[.,]\d+)?')
_ACUTES = re.compile(r'\u0301+')
# Sentence boundaries are shared for both voices; decimals and IP addresses do
# not have whitespace between dots. Bound input by bytes separately.
_BOUNDARY = re.compile(r'(?<=[.!?…])\s+|\n{2,}')


def canonical(text):
    return _ACUTES.sub('\u0301', piper_spelling(sdk_spelling(unicodedata.normalize('NFC', text))))


def legacy_numbers(text):
    """The Piper normalizer leaves integer tokens to eSpeak. Resolve leftovers
    here, for both engines, so the Giga acoustic adapter never sees digits."""
    from num2words import num2words
    digits = ('ноль', 'один', 'два', 'три', 'четыре', 'пять', 'шесть', 'семь', 'восемь', 'девять')
    def spell(m):
        token = m.group()
        if len(token) > 15 or token.startswith('0') and len(token) > 1:
            return ' '.join(digits[int(c)] if c.isdigit() else 'точка' for c in token)
        if '.' in token or ',' in token:
            a, b = re.split(r'[.,]', token)
            return num2words(int(a), lang='ru') + ' и ' + ' '.join(digits[int(c)] for c in b)
        return num2words(int(token), lang='ru')
    # Only ASCII numbers are fed to num2words; Unicode decimal numerals are
    # transformed into their value first.
    text = ''.join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in text)
    return _NUM.sub(spell, text)


from frontend_contract import DEFAULTS as FRONTEND_DEFAULTS, native_stages, needs_pulsar
from pulsar_text import PulsarText, LATIN, VOWELS


def merge_marks(source, output):
    """Import only accents and restored ё. Preserve user stress, punctuation and case."""
    words = iter(_WORD.finditer(sdk_spelling(output)))
    def key(word):
        return word.replace('+','').lower().replace('ё','е')
    def annotate(match):
        word = match.group()
        other = next(words, None)
        if other is None or key(word) != key(other.group()):
            raise ValueError('Accent engine changed the lexical sequence')
        if '+' in word or 'ё' in word.lower():
            return word
        result = []
        letters = iter(word)
        for char in other.group():
            if char == '+':
                result.append(char)
            else:
                original = next(letters)
                if char.lower() == 'ё':
                    original = 'Ё' if original.isupper() else 'ё'
                result.append(original)
        return ''.join(result)
    result = _WORD.sub(annotate,source)
    if next(words,None) is not None:
        raise ValueError('Accent engine added words')
    return result


def fallback(text):
    def lookup(m):
        word=m.group()
        if '+' in word or 'ё' in word.lower(): return word
        vowels=[i for i,c in enumerate(word.lower()) if c in VOWELS]
        if not vowels: return word
        pos=vowels[-2] if len(vowels)>1 else vowels[0]
        return word[:pos]+'+'+word[pos:]
    return _WORD.sub(lookup,text)


class Pipeline:
    def __init__(self,cfg,*,pulsar=None,native=None,ruaccent=None):
        self.cfg={**FRONTEND_DEFAULTS,**cfg}
        self.accent = self.cfg['frontend_accent']
        self.ruaccent = ruaccent
        if self.accent == 'ruaccent' and ruaccent is None:
            from ruaccent_models import load_small
            self.ruaccent = load_small(self.cfg.get('frontend_threads', 1))
        stages=native_stages(self.cfg)
        self.native=native
        if native is None and stages:
            from gigaedge_models import prepare
            self.native=Frontend(prepare('tts',text_only=True,text_stages=stages)/'model',stages=stages,
                                 threads=self.cfg.get('frontend_threads',1))
        self.pulsar=pulsar
        if pulsar is None and needs_pulsar(self.cfg):
            self.pulsar=PulsarText(self.cfg)

    def accentuate(self, text):
        if self.accent == 'ruaccent':
            return self.ruaccent.process_all(text)
        if self.accent == 'gigaedge':
            return self.native.transform(text.lower(), 'S')
        if self.accent != 'silero':
            raise ValueError('Unknown accent engine')
        p = self.pulsar
        marked = p.homographs(p.yo(text))
        marked = p.unknown(p.dictionary(marked))
        return fix(text, p.neural_yo(fallback(marked)))

    def prepare(self,raw, timings=None, preview=None):
        started = time.monotonic()
        if not raw.strip():return raw
        if not _RUS.search(raw) and not _LAT.search(raw) and not any(c.isdecimal() for c in raw):return raw
        raw=sdk_spelling(raw.replace('\x00',''))
        if self.pulsar is not None:self.pulsar.start_request()
        if self.accent == 'silero': raw=pre_mark(raw)
        foreign=self.cfg['frontend_foreign']
        if self.cfg['frontend_normalizer']=='gigaedge':
            # Retain original unit/number/abbreviation tokens. The native
            # normalizer calls the selected reader only for foreign words.
            if foreign=='pulsar':
                words={m.group() for m in LATIN.finditer(raw)}
                mapping={}
                for word in words:
                    mapping[word]=self.pulsar.foreign(word)
                    mapping.setdefault(word.lower(),self.pulsar.foreign(word.lower()))
                rows='\n'.join(k+'\t'+v for k,v in sorted(mapping.items()) if v)
                raw += '\x00'+rows
            mark = time.monotonic()
            normal=self.native.transform(raw,'N')
            foreign_time = mark-started if foreign == 'pulsar' else 0
            normal_time = time.monotonic()-mark
        else:
            normal=self.pulsar.normalize(raw)
            mark = time.monotonic()
            normal_time = mark-started
            if foreign=='pulsar':normal=self.pulsar.foreign(normal)
            else:normal=LATIN.sub(lambda m:self.native.transform(m.group(),'F'),normal)
            foreign_time = time.monotonic()-mark
        mark = time.monotonic()
        normal=sdk_spelling(normal)
        if preview is not None:
            preview.append(canonical(normal[:2048]).encode('utf-8')[:PREVIEW_BYTES])
        result = canonical(merge_marks(normal, self.accentuate(normal)))
        if timings is not None:
            timings[:] = (normal_time, foreign_time, time.monotonic()-mark)
        return result

    def close(self):
        if self.native is not None:self.native.close()


async def serve(socket, pipeline):
    lock = asyncio.Lock()
    async def request(reader, writer):
        try:
            async with asyncio.timeout(90):
                try:
                    n = U32.unpack(await reader.readexactly(4))[0]
                except asyncio.IncompleteReadError as exc:
                    if not exc.partial: return  # readiness probe, no request
                    raise
                measure = bool(n & MEASURE)
                preview = [] if n & PREVIEW else None
                n &= ~(MEASURE | PREVIEW)
                if not 0 < n <= LIMIT: raise ValueError('text size')
                text = (await reader.readexactly(n)).decode('utf-8')
                async with lock:
                    if measure or preview is not None:
                        timings = [0., 0., 0.]
                        result = await asyncio.to_thread(pipeline.prepare, text, timings, preview)
                    else:
                        result = await asyncio.to_thread(pipeline.prepare, text)
                out = result.encode('utf-8')
                if len(out) > LIMIT * 4: raise ValueError('prepared size')
                writer.write(U32.pack(len(out)) + out + (TIMES.pack(*timings) if measure else b''))
                if preview is not None:
                    sample = preview[0] if preview else b''
                    writer.write(U32.pack(len(sample)) + sample)
                await writer.drain()
        except Exception as exc:
            diagnostics.emit('Текстовый конвейер · ошибка обработки · ' + diagnostics.code(exc))
            try:
                writer.write(U32.pack(0xffffffff)); await writer.drain()
            except (OSError, RuntimeError): pass
        finally:
            writer.close()
            try: await writer.wait_closed()
            except OSError: pass
    server = await asyncio.start_unix_server(request, socket)
    try:
        async with server: await server.serve_forever()
    finally: pipeline.close()


async def prepare(worker, text):
    if not text.strip(): return text
    raw = text.encode('utf-8')
    if len(raw) > LIMIT: raise ValueError('text size')
    trace = diagnostics.current()
    measure = bool(trace and trace.detail)
    preview = bool(trace and trace.want_text())
    with diagnostics.phase('подготовка текста', 120):
        result, normalized = await _exchange(worker, raw, trace, measure, preview)
    if trace:
        trace.prepared(text, normalized, result)
    return result


async def _exchange(worker, raw, trace, measure, preview):
    async with worker.connection() as (reader, writer):
        async with asyncio.timeout(120):
            flags = (MEASURE if measure else 0) | (PREVIEW if preview else 0)
            writer.write(U32.pack(len(raw) | flags) + raw)
            await writer.drain()
            n = U32.unpack(await reader.readexactly(4))[0]
            if n > LIMIT * 4: raise RuntimeError('Frontend failed')
            result = (await reader.readexactly(n)).decode('utf-8')
            if measure:
                data = TIMES.unpack(await reader.readexactly(TIMES.size))
                for label, seconds in zip(('нормализация', 'иностранные слова', 'ударения'), data):
                    trace.add(label, seconds)
            normalized = ''
            if preview:
                n = U32.unpack(await reader.readexactly(4))[0]
                if n > PREVIEW_BYTES:
                    raise RuntimeError('Invalid diagnostic frame')
                normalized = (await reader.readexactly(n)).decode('utf-8', 'ignore')
            return result, normalized


class SentenceBuffer:
    def __init__(self): self.pending = ''
    def feed(self, text):
        self.pending += text
        if len(self.pending.encode('utf-8')) > LIMIT: raise ValueError('text size')
        parts = _BOUNDARY.split(self.pending)
        self.pending = parts.pop()
        return [s for s in parts if s.strip()]
    def finish(self):
        last, self.pending = self.pending, ''
        return last
