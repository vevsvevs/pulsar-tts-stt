"""Вывести нормализованный текст и фонемы для сравнения двух окружений."""

import argparse
import json
from pathlib import Path
from frontend_pipeline import Pipeline
from settings import DEFAULTS

try:
    from piper_tts.config import PhonemeType, PiperConfig
    from piper_tts.phonemize_espeak import EspeakPhonemizer
except ModuleNotFoundError:
    from piper.config import PhonemeType, PiperConfig
    from piper.phonemize_espeak import EspeakPhonemizer
from smoke import PHRASES, VOICE, require


def capture(voice_dir: Path) -> list[dict]:
    pipeline = Pipeline(DEFAULTS)
    phrases = PHRASES.read_text(encoding="utf-8").splitlines()
    config_path = voice_dir / f"{VOICE}.onnx.json"
    config_data = json.loads(config_path.read_text(encoding="utf-8"))
    config = PiperConfig.from_dict(config_data)
    require(
        config.phoneme_type == PhonemeType.ESPEAK and config.espeak_voice == "ru",
        "Ожидался русский eSpeak в конфигурации голоса",
    )
    phonemizer = EspeakPhonemizer()
    rows = []
    for phrase in phrases:
        text = pipeline.prepare(phrase)
        require(bool(text.strip()), f"Пустой результат нормализации: {phrase}")
        phonemes = phonemizer.phonemize(config.espeak_voice, text, vowel_clusters=config.vowel_clusters)
        require(any(phonemes), f"Пустой результат фонемизации: {text}")
        rows.append({"text": phrase, "spans": [{"normalized": text, "phonemes": phonemes}]})
    pipeline.close()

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
    print(json.dumps(capture(args.voice_dir), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
