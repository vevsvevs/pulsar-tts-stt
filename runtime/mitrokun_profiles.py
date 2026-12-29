"""Original mitrokun text stages for the two pinned Piper profiles.

Keep each release in a separate package so that RussianNormalizer's shared
dictionaries, cached homograph lists and selected marker rules cannot leak
between versions. Audio and Wyoming transport remain owned by Pulsar TTS/STT.
"""
from functools import lru_cache
import importlib
import importlib.util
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

    def sentence(self, text):
        """Same language calls and order as PiperEventHandler for Russian."""
        if self.handler._LATIN_CHECK_PATTERN.search(text):
            text = self.english.normalize(text)
        return self.accent(self.russian.normalize(text))

    def prepare(self, text):
        """Use the original boundary detector on complete input, never a packet."""
        detector = self.handler.SentenceBoundaryDetector()
        parts = [self.sentence(s) for s in detector.add_chunk(text) if s.strip()]
        tail = detector.finish()
        if tail:
            parts.append(self.sentence(tail))
        return " ".join(parts)

    def close(self):
        self.english = self.russian = self.accentor = None
        if self.profile == "silero":
            # The method cache keys include each Lookup instance and thus
            # its SQLite connection. Never carry old handles across reloads.
            import silero_stress
            silero_stress.Lookup.get.cache_clear()
