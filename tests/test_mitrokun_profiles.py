"""Offline image check against the two unmodified upstream event handlers."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

from mitrokun_profiles import Mitrokun, ROOT

CASES = (
    "В детской 18,5 °C.", "18.5 градусов", "02:15", "02:57", "02:58",
    "Включи Bluetooth!", "Свет выключен", "Все еще дома?", "МГУ, ул. Ленина, д. 5.",
    "Открой замок.", "Старинный замок.", "Открой з+амок.", "Открой замо́к.",
    "В XXI веке.", "Сегодня 12.03.2026.", "Всё хорошо. Свет выключен.",
    "Батарейка села.", "Открой двери.", "Я плачу за воду.", "Все ушли.",
    "Датчик CO2 показывает 800 ppm.", "Что с сетью?", "Свет включён! Отлично.",
)


async def original(pipe, raw):
    upstream = pipe.handler
    # Keep upstream voice routing and its bound methods, without starting
    # Wyoming or loading another set of normalizers for each test phrase.
    state = object.__new__(upstream.PiperEventHandler)
    state.eng_normalizer, state.rus_normalizer = pipe.english, pipe.russian
    state.accentor = pipe.accentor
    state.cli_args = SimpleNamespace(voice="ru", speaker=None, en_voice=None, en_speaker=None)
    state.voices_info = {"ru": {"espeak": {"voice": "ru"}}}
    state._is_first_sentence_in_event = False
    state._last_voice = state._buffer_voice = None
    state._buffer_char_limit = 100000
    state._sentence_buffer = []
    detector = upstream.SentenceBoundaryDetector()
    for sentence in [*detector.add_chunk(raw), detector.finish()]:
        if sentence:
            await state._process_and_synthesize(sentence, SimpleNamespace(voice=None))
    return " ".join(state._sentence_buffer)


def check_streaming():
    from frontend_pipeline import SentenceBuffer
    for chunks in (
        ('В детской 18.', '5 градусов. '),
        ('В детской 18', '.5 градусов.', ' '),
        ('В детской 18.5 градусов. ',),
    ):
        buf = SentenceBuffer()
        for chunk in chunks[:-1]:
            assert buf.feed(chunk) == []
        assert buf.feed(chunks[-1]) == ['В детской 18.5 градусов.']
        assert not buf.finish().strip()
    buf = SentenceBuffer()
    for part in ('ул. ', 'Садовая, д. ', '12.03.', '2026', ' в 02:', '57'):
        assert buf.feed(part) == []
    assert buf.finish() == 'ул. Садовая, д. 12.03.2026 в 02:57'
    assert buf.feed('Закрой двери. ') == ['Закрой двери.']


async def main():
    check_streaming()
    assert (ROOT / "espeak-ng-data/ru_dict").stat().st_size == 9035344
    first = None
    for profile in ("silero", "ruaccent"):
        pipe = Mitrokun(profile, 2)
        try:
            assert Path(pipe.handler.__file__).parent == ROOT / profile
            assert pipe.russian.yo_map and pipe.russian.stress_map
            assert pipe.handler.get_correction_words()
            if first is not None:
                assert first is not type(pipe.russian)
            first = type(pipe.russian)
            for raw in CASES:
                reference = await original(pipe, raw)
                actual = pipe.prepare(raw)
                assert actual == reference and actual.strip(), (profile, raw, actual, reference)
                assert pipe.accent(raw) == pipe.handler.preprocess_text_for_stress(raw, pipe.accentor)
            assert "за́мок" in pipe.prepare("Открой з+амок.")
            assert "замо́к" in pipe.prepare("Открой замо́к.")
            spoken = pipe.prepare("В 02:57 включи OpenAI. Сейчас 21 °C. Дата 15.02.2026.", for_vits=True)
            plain = spoken.lower().replace("+", "").replace("ё", "е")
            assert not any(c.isdigit() or (c.isascii() and c.isalpha()) for c in spoken), spoken
            assert "семь" in plain and "градус" in plain and "опен" in plain, spoken
            assert "февраля" in plain, spoken
            assert "з+амок" in pipe.prepare("Открой з+амок.", for_vits=True).lower()
            assert "зам+ок" in pipe.prepare("Открой замо́к.", for_vits=True).lower()
            assert "torch" not in sys.modules
            print("MITROKUN_MATCH", profile, len(CASES), flush=True)
        finally:
            pipe.close()


if __name__ == "__main__":
    asyncio.run(main())
