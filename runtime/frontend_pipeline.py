"""One text service, independent of all acoustic workers; canonical NFC + acute."""
import asyncio
import json
import re
import struct
import unicodedata
from pathlib import Path

from experiment_frontend import Frontend, sdk_spelling, piper_spelling
from stress_fix_ru import fix, pre_mark

LIMIT = 64000
U32 = struct.Struct('<I')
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


from frontend_contract import DEFAULTS as FRONTEND_DEFAULTS, native_stages
from pulsar_text import PulsarText, LATIN, case_like, VOWELS


def merge_marks(source, output, *, yo=True):
    """Keep lexical alignment, case and prior marks across a provider boundary.
    A dictionary can mark stress but may not independently pick ё spelling.
    """
    a=list(_WORD.finditer(source)); b=list(_WORD.finditer(output))
    key=lambda w:w.replace('+','').lower().replace('ё','е')
    if len(a)!=len(b) or any(key(x.group())!=key(y.group()) for x,y in zip(a,b)):
        raise ValueError('Frontend stage changed the lexical sequence')
    for x,y in reversed(list(zip(a,b))):
        original=x.group(); result=y.group()
        if '+' in original:
            result=original
        else:
            if not yo:
                # A lexical stress entry with ё implies stress at that vowel,
                # but spelling decisions belong to the separate ё stage.
                raw_original=original.replace('+','').lower()
                out=[]; pos=0
                for c in result:
                    if c=='+': out.append(c);continue
                    if c.lower()=='ё' and raw_original[pos]=='е':
                        if not out or out[-1]!='+': out.append('+')
                        c='е'
                    out.append(c);pos+=1
                result=''.join(out)
            if 'ё' in original.lower():
                # Never remove the user's ё or an earlier stage's restoration.
                raw=original.lower(); out=[]; pos=0
                for c in result:
                    if c=='+': out.append(c);continue
                    if raw[pos]=='ё': c='ё'
                    out.append(c);pos+=1
                result=''.join(out)
            result=case_like(result,original)
        output=output[:y.start()]+result+output[y.end():]
    return output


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
    def __init__(self,cfg,*,pulsar=None,native=None):
        self.cfg={**FRONTEND_DEFAULTS,**cfg}
        self.rules=cfg.get('frontend_pulsar_rules',True)
        stages=native_stages(self.cfg)
        self.native=native
        if native is None and stages:
            from gigaedge_models import prepare
            self.native=Frontend(prepare('tts',text_only=True,text_stages=stages)/'model',stages=stages)
        self.pulsar=pulsar
        if pulsar is None and any(self.cfg[k]=='pulsar' for k in FRONTEND_DEFAULTS):
            self.pulsar=PulsarText(self.cfg)

    def choose(self,key,pfn,code,text,*,yo=True):
        if self.cfg[key]=='pulsar':
            output=getattr(self.pulsar,pfn)(text)
        else:
            output=self.native.transform(text.lower(),code)
        return merge_marks(text,sdk_spelling(output),yo=yo)

    def prepare(self,raw):
        if not raw.strip():return raw
        if not _RUS.search(raw) and not _LAT.search(raw) and not any(c.isdecimal() for c in raw):return raw
        raw=sdk_spelling(raw.replace('\x00',''))
        if self.pulsar is not None:self.pulsar.start_request()
        if self.rules:raw=pre_mark(raw)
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
                normal=self.native.transform(raw+'\x00'+rows,'N')
            else:normal=self.native.transform(raw,'N')
        else:
            normal=self.pulsar.normalize(raw)
            if foreign=='pulsar':normal=self.pulsar.foreign(normal)
            else:normal=LATIN.sub(lambda m:self.native.transform(m.group(),'F'),normal)
        normal=sdk_spelling(normal)
        text=self.choose('frontend_yo','yo','Y',normal)
        text=self.choose('frontend_homographs','homographs','H',text)
        text=self.choose('frontend_dictionary','dictionary','D',text,yo=False)
        text=self.choose('frontend_stress','unknown','U',text,yo=False)
        text=fallback(text)
        if self.cfg['frontend_yo']=='pulsar':text=self.pulsar.neural_yo(text)
        if self.rules:text=fix(normal,text)
        return canonical(text)

    def close(self):
        if self.native is not None:self.native.close()


async def serve(socket, pipeline):
    lock = asyncio.Lock()
    async def request(reader, writer):
        try:
            async with asyncio.timeout(90):
                n = U32.unpack(await reader.readexactly(4))[0]
                if not 0 < n <= LIMIT: raise ValueError('text size')
                text = (await reader.readexactly(n)).decode('utf-8')
                async with lock:
                    result = await asyncio.to_thread(pipeline.prepare, text)
                out = result.encode('utf-8')
                if len(out) > LIMIT * 4: raise ValueError('prepared size')
                writer.write(U32.pack(len(out)) + out)
                await writer.drain()
        except (OSError, ValueError, TimeoutError, RuntimeError, asyncio.IncompleteReadError):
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
    async with worker.connection() as (reader, writer):
        async with asyncio.timeout(120):
            writer.write(U32.pack(len(raw)) + raw)
            await writer.drain()
            n = U32.unpack(await reader.readexactly(4))[0]
            if n > LIMIT * 4: raise RuntimeError('Frontend failed')
            return (await reader.readexactly(n)).decode('utf-8')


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
