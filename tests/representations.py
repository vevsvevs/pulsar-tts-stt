"""Вывести нормализованный текст и фонемы для сравнения двух окружений."""

import argparse
import asyncio
import json
from pathlib import Path

import cpu_threads
import latin_ru
import stress_fix_ru
import units_ru

try:
    from piper_tts.config import PhonemeType, PiperConfig
    from piper_tts.phonemize_espeak import EspeakPhonemizer
except ModuleNotFoundError:
    from piper.config import PhonemeType, PiperConfig
    from piper.phonemize_espeak import EspeakPhonemizer
from smoke import PHRASES, VOICE, require
from wyoming.info import Info
from wyoming.tts import Synthesize
from wyoming_piper.handler import PiperEventHandler


class RepresentationHandler(PiperEventHandler):
    """Снять текст на входе в синтез, не запуская акустическую модель."""

    normalized: list[str]

    async def _handle_synthesize(
        self,
        synthesize: Synthesize,
        send_stop: bool = True,
        break_type: str | None = None,
    ) -> bool:
        require(break_type is None, f"Неожиданный разрыв: {break_type}")
        self.normalized.append(synthesize.text)
        return True


async def capture(voice_dir: Path) -> list[dict]:
    cpu_threads.install()
    units_ru.install()
    stress_fix_ru.install()
    latin_ru.install()
    from silero_stress import load_accentor

    accentor = load_accentor()
    phrases = PHRASES.read_text(encoding="utf-8").splitlines()
    require("д+ома" in accentor(phrases[0]), "Silero Stress не ставит ударение в «до́ма»")

    config_path = voice_dir / f"{VOICE}.onnx.json"
    config_data = json.loads(config_path.read_text(encoding="utf-8"))
    config = PiperConfig.from_dict(config_data)
    require(
        config.phoneme_type == PhonemeType.ESPEAK and config.espeak_voice == "ru",
        "Ожидался русский eSpeak в конфигурации голоса",
    )
    phonemizer = EspeakPhonemizer()
    args = argparse.Namespace(voice=VOICE, data_dir=[voice_dir], no_normalization=False, yo=True)
    # Сетевой транспорт не нужен: обработчик заканчивает работу до отправки событий аудио.
    handler = RepresentationHandler(Info(), args, {VOICE: config_data}, accentor, None, None)
    require(
        handler.eng_normalizer is not None and handler.rus_normalizer is not None,
        "Не загружены нормализаторы Wyoming Piper",
    )

    rows = []
    for phrase in phrases:
        handler.normalized = []
        await handler.handle_event(Synthesize(text=phrase).event())
        require(bool(handler.normalized), f"Пустой результат нормализации: {phrase}")
        spans = []
        for text in handler.normalized:
            phonemes = phonemizer.phonemize(
                config.espeak_voice, text, vowel_clusters=config.vowel_clusters
            )
            require(any(phonemes), f"Пустой результат фонемизации: {text}")
            spans.append({"normalized": text, "phonemes": phonemes})
        rows.append({"text": phrase, "spans": spans})

    def normalized(index: int) -> str:
        return " ".join(span["normalized"] for span in rows[index]["spans"]).lower()

    for index in (0, 1):
        require("до́ма" in normalized(index), f"Ударение потеряно: {normalized(index)}")
    brands = normalized(8).replace("\u0301", "")
    require("спотифай" in brands and "опен эй ай" in brands, f"Латиница: {brands}")
    temperature = normalized(10).replace("\u0301", "")
    require("градус" in temperature and "°" not in temperature, f"Единицы: {temperature}")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--voice-dir", type=Path, default=Path("build/voice"))
    args = parser.parse_args()
    print(json.dumps(asyncio.run(capture(args.voice_dir)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
