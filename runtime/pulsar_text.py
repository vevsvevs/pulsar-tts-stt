"""Adapters for the pinned Pulsar Voices, Mitrokun and Silero resources.

The stages exchange ordinary Russian spelling with explicit '+vowel' marks.
The model's own vocabulary and binary class mapping stay with the model.
"""
import re
import sqlite3
from functools import lru_cache


class Spelling:
    """Read only the words in this utterance. The database is part of the image."""
    def __init__(self):
        self.db = sqlite3.connect("file:/opt/yo.sqlite?immutable=1", uri=True, check_same_thread=False)
        self.db.execute("PRAGMA cache_size=-128")

    @lru_cache(maxsize=512)
    def get(self, word):
        row = self.db.execute("SELECT value FROM spelling WHERE key=?", (word,)).fetchone()
        return row[0] if row else None

from experiment_frontend import sdk_spelling

WORD = re.compile(r'\+?[а-яёА-ЯЁ]+(?:[-+][а-яёА-ЯЁ]+)*')
PART = re.compile(r'[а-яёА-ЯЁ+]+')
VOWELS = 'аеёиоуыэюя'
LATIN = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-ž]+(?:['’-][A-Za-zÀ-ÖØ-öø-ÿĀ-ž]+)*")


def plain(word):
    return word.replace('+','').lower()


def stress_at(raw, pos):
    return raw[:pos]+'+'+raw[pos:]


def marked_word(word):
    return '+' in word or 'ё' in word.lower()


class PulsarText:
    def __init__(self, cfg):
        p=lambda key:cfg[key]=='pulsar'
        self.ru=None
        self.en=None
        self.cache={}
        silero = cfg['frontend_accent'] == 'silero'
        if p('frontend_normalizer') or silero:
            from wyoming_piper.russian_normalizer import RussianNormalizer
            # One normalizer instance; its word maps are process-wide. The
            # normalizer adapter below does not invoke its dictionary phase.
            class SelectedRussian(RussianNormalizer):
                def _load_yo_dictionary(self):
                    # The normalizer builds a second set of all keys on init.
                    # Neither set is needed in our stage-specific adapter.
                    pass

                def _load_stress_dictionary(self):
                    if silero: super()._load_stress_dictionary()
            self.ru=SelectedRussian(use_yo=silero)
            if silero:
                self.ru.yo_map = Spelling()
        if p('frontend_foreign'):
            from wyoming_piper.english_normalizer import EnglishNormalizer
            self.en=EnglishNormalizer()
        self.a=self.h=None
        if silero:
            from silero_stress import load_components
            self.a,self.h=load_components(
                accent_rules=True, accent_model=True, homograph_rules=True, homograph_model=True,
                threads=cfg.get('frontend_threads',1))

    def start_request(self):
        self.cache.clear()

    def normalize(self,text):
        from units_ru import expand_units
        # The pinned fork's normalization-only stages, with its same
        # date/century/number/abbreviation algorithms. No word dictionaries,
        # context/yo inference or foreign reader inside this call.
        text=expand_units(text)
        for name in ('_process_abbreviations','_process_adverbs','_process_plus_signs',
                     '_process_initials_wrapper','_process_roman_centuries','_process_numeric_blocks',
                     '_process_introductory_vowels'):
            text=getattr(self.ru,name)(text)
        from frontend_pipeline import legacy_numbers
        return sdk_spelling(legacy_numbers(text))

    def foreign(self,text):
        from latin_ru import known_to_cyrillic,to_cyrillic
        return sdk_spelling(to_cyrillic(self.en.normalize(known_to_cyrillic(text))))

    def yo(self,text):
        # The fork's context ё rules and dictionary, without user stress data.
        text=self.ru.vse_yoficator.process(text)
        text=self.ru.vsem_yoficator.process(text)
        def lookup(m):
            word=m.group()
            if marked_word(word): return word
            replacement=self.ru.yo_map.get(plain(word))
            return self.ru._restore_case(word,replacement) if replacement else word
        return PART.sub(lookup,text)

    def homographs(self,text):
        # The original HomoSolver owns rule priority, candidate readings,
        # tokenization and neural classification together. No second pass.
        return self.h(text,put_stress=True,put_yo=True)

    def dictionary(self,text):
        # user.txt + Silero fixed exceptions; no neural prediction. Retain the
        # selected ё provider's spelling (except explicit user ё).
        use_yo=self.ru.use_yo
        try:
            self.ru.use_yo=False
            text=WORD.sub(self.ru._apply_fix_match,text)
            text=re.sub(r"\bО\+рдена\b", "+Ордена",text)
        finally:
            self.ru.use_yo=use_yo
        def exception(m):
            word=m.group()
            if marked_word(word): return word
            key=plain(word)
            if key not in self.a.exceptions: return word
            index,_=self.a.exceptions[key]
            if 0<=index<len(word) and word[index].lower() in VOWELS:
                return stress_at(word,index)
            return word
        return PART.sub(exception,text)

    def predictions(self,words):
        missing=list(dict.fromkeys(w for w in words if w and w not in self.cache))
        if missing:
            stress,si,yo,yi=self.a._get_model_preds(missing)
            for i,w in enumerate(missing):
                self.cache[w]=(float(stress[i][si[i]]),int(si[i]),float(yo[i][yi[i]]),int(yi[i]))
        return self.cache

    def unknown(self,text):
        words=[plain(m.group()) for m in PART.finditer(text) if not marked_word(m.group())]
        self.predictions(words)
        def lookup(m):
            word=m.group()
            if marked_word(word): return word
            key=plain(word)
            if not key: return word
            vowels=[i for i,c in enumerate(key) if c in VOWELS]
            if not vowels: return word
            if len(vowels)==1: return stress_at(word,vowels[0])
            prob,index,_,_=self.cache[key]
            # No invented dictionary answer: unresolved words receive common
            # acoustic fallback stress only after the selected model.
            if prob>0.5 and 0<=index<len(vowels): return stress_at(word,vowels[index])
            return word
        return PART.sub(lookup,text)

    def neural_yo(self,text):
        # Same Accent session and per-request predictions as unknown stress.
        # Restore ё only when it agrees with the already selected stress.
        words=[plain(m.group()) for m in PART.finditer(text) if 'е' in plain(m.group()) and 'ё' not in plain(m.group())]
        self.predictions(words)
        def lookup(m):
            word=m.group(); key=plain(word)
            if key not in self.cache or 'ё' in key: return word
            if key in self.a.exceptions:
                _,pos=self.a.exceptions[key]
            else:
                _,_,prob,index=self.cache[key]
                es=[i for i,c in enumerate(key) if c=='е']
                pos=es[index-1] if prob>0.5 and 0<index<=len(es) else -1
            if pos<0 or pos>=len(key) or key[pos]!='е': return word
            # The stress lies before this letter in the marked representation.
            if '+' not in word: return word
            cursor=0
            for j,c in enumerate(word):
                if c=='+': continue
                if cursor==pos:
                    if j>0 and word[j-1]=='+':
                        return word[:j]+('Ё' if c.isupper() else 'ё')+word[j+1:]
                    return word
                cursor+=1
            return word
        return PART.sub(lookup,text)
