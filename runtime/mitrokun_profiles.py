"""Original mitrokun text stages for the two pinned Piper profiles.

Keep each release in a separate package so that RussianNormalizer's shared
dictionaries, cached homograph lists and selected marker rules cannot leak
between versions. Audio and Wyoming transport remain owned by Pulsar TTS/STT.
"""
from functools import lru_cache
import importlib
import importlib.util
import re
from pathlib import Path
import sys

ROOT = Path("/opt/mitrokun")


@lru_cache(maxsize=2)
def _handler(profile):
    if profile not in ("silero", "ruaccent"):
        raise ValueError(f"Unknown text profile {profile}")
    import wyoming_piper

    folder = ROOT / profile
    name = "_pulsar_mitrokun_" + profile
    # The unmodified fork imports its Wyoming download module, supplied by the
    # common Wyoming Piper wheel. Every language module lives in the first path.
    spec = importlib.util.spec_from_file_location(
        name, folder / "__init__.py",
        submodule_search_locations=[str(folder), *wyoming_piper.__path__],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        handler = importlib.import_module(name + ".handler")
        if not (handler.ENG_AVAILABLE and handler.RUS_AVAILABLE):
            raise ImportError("Mitrokun normalizers unavailable")
        return handler
    except Exception:
        for key in list(sys.modules):
            if key == name or key.startswith(name + "."):
                del sys.modules[key]
        raise


def _silero(threads):
    # Load the high-level SileroStress callable with the same ONNX-backed
    # components as silero_stress.load_accentor(), honoring the worker setting.
    import silero_stress
    from frontend import SileroStress

    model = SileroStress.__new__(SileroStress)
    model.accentor, model.homosolver = silero_stress.load_components(
        accent_rules=True, accent_model=True, homograph_rules=True,
        homograph_model=True, threads=threads,
    )
    return model


_FEMININE_TIME = re.compile(r'\s+(?:минут[ауые]?|секунд[ауые]?|недел[яюьи])\b', re.I)
_MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
           'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')


def _calendar_date(match):
    """Let Mitrokun decline the day and year before its decimal-number rule."""
    from datetime import date
    day, month, year = map(int, match.group(1, 2, 3))
    try:
        date(year, month, day)
    except ValueError:
        return match[0]
    return f'{day} {_MONTHS[month - 1]} {year} {match[4] or "года"}'


def _vits_words(text):
    """Finish the conversions which the Piper profiles delegate to eSpeak."""
    from num2words import num2words
    from latin_ru import to_cyrillic

    def cardinal(n, gender='m'):
        return num2words(n, lang='ru', gender=gender)

    def clock(m):
        def unit(n, one, few, many, gender):
            form = many if 11 <= n % 100 <= 14 else (
                one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many)
            return cardinal(n, gender) + ' ' + form
        hour, minute = map(int, m.groups())
        a = unit(hour, 'час', 'часа', 'часов', 'm')
        b = unit(minute, 'минута', 'минуты', 'минут', 'f')
        return a + ' ' + b

    def digits(m):
        value = m[0]
        if len(value) > 15 or (value.startswith('0') and len(value) > 1):
            return ' '.join(cardinal(int(d)) for d in value)
        feminine = _FEMININE_TIME.match(m.string, m.end())
        return cardinal(int(value), 'f' if feminine else 'm')

    text = re.sub(r'(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])', clock, text)
    text = re.sub(r'(?<!\w)[−-](?=\d)', 'минус ', text)
    text = re.sub(r'(?<=[а-яёa-z])(?=\d)|(?<=\d)(?=[а-яёa-z])', ' ', text, flags=re.I)
    text = re.sub(r'\d+', digits, text)
    # Both pinned user dictionaries contain one post-vowel stress mark.
    text = re.sub(r'\b(о)\+(?=рдена\b)', r'+\1', text, flags=re.I)
    text = re.sub(r'\+(?![аеёиоуыэюя])', ' плюс ', text, flags=re.I)
    return to_cyrillic(text)


class Mitrokun:
    def __init__(self, profile, threads):
        self.profile = profile
        self.handler = _handler(profile)
        if profile == "silero":
            self.accentor = _silero(threads)
        else:
            from ruaccent_models import load_small
            self.accentor = load_small(threads)
            self.accentor.analyze("Проверка прогрева.")
        self.english = self.handler.EnglishNormalizer()
        self.russian = self.handler.RussianNormalizer(use_yo=True)

    def accent(self, text):
        """Apply the fork's own selection of homographs and user markers."""
        return self.handler.preprocess_text_for_stress(text, self.accentor)

    def sentence(self, text, *, for_vits=False):
        if for_vits:
            from experiment_frontend import sdk_spelling
            from units_ru import expand_units
            # The fork protects explicit + marks during dictionary lookup.
            text = expand_units(sdk_spelling(text))
            text = re.sub(r'\b(\d{1,2})\.(\d{2})\.(\d{4})\b(?:\s+(год[а-яё]{0,3})\b)?',
                          _calendar_date, text, flags=re.I)
        if self.handler._LATIN_CHECK_PATTERN.search(text):
            text = self.english.normalize(text)
        text = self.russian.normalize(text)
        if not for_vits:
            return self.accent(text)
        # Piper's handler only needs selected homographs. VITS needs all
        # stresses, computed once by the same already resident accentor.
        words = _vits_words(sdk_spelling(text))
        marked = (self.accentor.process_all(words) if self.profile == 'ruaccent'
                  else self.accentor(words))
        return sdk_spelling(marked)

    def prepare(self, text, *, for_vits=False):
        """Use the original boundary detector on complete input, never a packet."""
        detector = self.handler.SentenceBoundaryDetector()
        parts = [self.sentence(s, for_vits=for_vits) for s in detector.add_chunk(text) if s.strip()]
        tail = detector.finish()
        if tail:
            parts.append(self.sentence(tail, for_vits=for_vits))
        return " ".join(parts)

    def close(self):
        self.english = self.russian = self.accentor = None
        if self.profile == "silero":
            # The method cache keys include each Lookup instance and thus
            # its SQLite connection. Never carry old handles across reloads.
            import silero_stress
            silero_stress.Lookup.get.cache_clear()
