"""Проверка работающего Wyoming-сервера через TCP на loopback."""

import argparse
import asyncio
import json
import math
import os
import sys
import time
from array import array
from pathlib import Path

from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncTcpClient
from wyoming.error import Error
from wyoming.event import Event
from wyoming.info import Describe, Info
from wyoming.tts import (
    Synthesize,
    SynthesizeChunk,
    SynthesizeStart,
    SynthesizeStop,
    SynthesizeStopped,
    SynthesizeVoice,
)

VOICE = "ru_RU-alisa-medium"
PCM = (int(os.environ.get("ALISA_TEST_RATE", "22050")), 2, 1)
PHRASES = Path(__file__).with_name("phrases.txt")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


async def receive(client: AsyncTcpClient, *, allow_error: bool = False) -> Event:
    event = await client.read_event()
    if event is None:
        raise ConnectionError("Сервер закрыл соединение до конца ответа")
    if Error.is_type(event.type) and not allow_error:
        error = Error.from_event(event)
        raise RuntimeError(f"Wyoming Error {error.code}: {error.text}")
    return event


async def describe(client: AsyncTcpClient, reference: bool, timeout: float) -> None:
    async with asyncio.timeout(timeout):
        await client.write_event(Describe().event())
        event = await receive(client)
    require(Info.is_type(event.type), f"Вместо Info получено {event.type}")
    require(
        not Info.from_event(event).asr or "CHECK_MODEL" in os.environ, "STT включён без настройки"
    )
    programs = Info.from_event(event).tts
    require(len(programs) == 1, f"Ожидалась одна TTS-программа, получено {len(programs)}")
    (program,) = programs
    expected_name = os.getenv("EXPECTED_TTS", "piper")
    require(program.name == expected_name and program.installed, f"Движок: {program.name}")
    if expected_name in ("Pulsar TTS", "Pulsar TTS Dev"):
        require(program.voices[0].description == "Alisa", "Неверное имя голоса")
    require(program.supports_synthesize_streaming, "Piper не объявил потоковый синтез")
    voices = [voice for voice in program.voices if voice.name == VOICE]
    if not reference:
        require(
            {v.name for v in program.voices} == {VOICE, "ru_RU-gigaedge-female", "ru_RU-gigaedge-male"},
            f"Неверный список голосов: {program.voices}",
        )
    require(len(voices) == 1, f"В каталоге должна быть ровно одна запись для {VOICE}")
    (voice,) = voices
    require(voice.installed, f"Голос {VOICE} не установлен")
    require(voice.languages == ["ru"], f"Неожиданные языки: {voice.languages}")


def check_format(audio: AudioStart | AudioChunk) -> None:
    fmt = (audio.rate, audio.width, audio.channels)
    require(fmt == PCM, f"Формат PCM {fmt}, ожидался {PCM}")


def read_chunk(event: Event) -> bytes:
    require(AudioChunk.is_type(event.type), f"Вместо AudioChunk получено {event.type}")
    chunk = AudioChunk.from_event(event)
    check_format(chunk)
    require(bool(chunk.audio) and len(chunk.audio) % PCM[1] == 0, "Некорректный PCM")
    return chunk.audio


def acoustic_stats(chunks: list[bytes]) -> dict:
    count = nonzero = peak = square_sum = 0
    for payload in chunks:
        samples = array("h", payload)
        if sys.byteorder != "little":
            samples.byteswap()
        count += len(samples)
        nonzero += len(samples) - samples.count(0)
        peak = max(peak, abs(min(samples)), abs(max(samples)))
        square_sum += sum(sample * sample for sample in samples)
    require(nonzero > 0, "Весь PCM состоит из нулей")
    return {
        "frames": count,
        "duration_s": count / PCM[0],
        "nonzero_fraction": nonzero / count,
        "peak": peak / 32768,
        "rms": math.sqrt(square_sum / count) / 32768,
    }


async def synthesize(
    client: AsyncTcpClient,
    case: str,
    parts: tuple[str, ...],
    timeout: float,
    *,
    default_voice: bool = False,
) -> dict:
    streaming = len(parts) > 1
    text = "".join(parts)
    voice = None if default_voice else SynthesizeVoice(name=VOICE)
    try:
        async with asyncio.timeout(timeout):
            start = time.perf_counter()
            if streaming:
                await client.write_event(SynthesizeStart(voice=voice).event())
                for part in parts[:-1]:
                    await client.write_event(SynthesizeChunk(text=part).event())
            else:
                await client.write_event(Synthesize(text=text, voice=voice).event())

            event = await receive(client)
            require(AudioStart.is_type(event.type), f"Вместо AudioStart: {event.type}")
            check_format(AudioStart.from_event(event))
            event = await receive(client)
            ttfa = time.perf_counter() - start
            chunks = [read_chunk(event)]
            if streaming:
                # Первый звук должен прийти до отправки остатка текста и SynthesizeStop.
                await client.write_event(SynthesizeChunk(text=parts[-1]).event())
                await client.write_event(SynthesizeStop().event())
            while not AudioStop.is_type((event := await receive(client)).type):
                chunks.append(read_chunk(event))
            elapsed = time.perf_counter() - start
            if streaming:
                event = await receive(client)
                require(
                    SynthesizeStopped.is_type(event.type),
                    f"Вместо SynthesizeStopped после AudioStop: {event.type}",
                )
        stats = acoustic_stats(chunks)
    except TimeoutError as error:
        raise RuntimeError(f"{case}: ответ не завершился за {timeout:g} с") from error
    except RuntimeError as error:
        raise RuntimeError(f"{case}: {error}") from error

    row = {
        "case": case,
        "text": text,
        "streaming": streaming,
        "rate_hz": PCM[0],
        "width_bytes": PCM[1],
        "channels": PCM[2],
        "chunks": len(chunks),
        "ttfa_s": ttfa,
        "elapsed_s": elapsed,
        "rtf": elapsed / stats["duration_s"],
        **stats,
    }
    print(
        f"{case}: {PCM[0]} Гц, {len(chunks)} блоков, {stats['duration_s']:.3f} с, "
        f"TTFA {ttfa * 1000:.0f} мс, RTF {row['rtf']:.3f}, "
        f"RMS {stats['rms']:.4f}, пик {stats['peak']:.4f}, "
        f"ненулевых {stats['nonzero_fraction']:.1%}",
        file=sys.stderr,
    )
    return row


async def reject_unknown_voice(client: AsyncTcpClient, timeout: float) -> None:
    voice = SynthesizeVoice(name="smoke-unknown-voice")
    async with asyncio.timeout(timeout):
        await client.write_event(Synthesize(text="Проверка.", voice=voice).event())
        event = await receive(client, allow_error=True)
    require(Error.is_type(event.type), f"Неизвестный голос вернул {event.type}, не Error")
    error = Error.from_event(event)
    require(
        error.code == "voice_not_found" and bool(error.text),
        f"Неизвестный голос: ожидался voice_not_found, получено {error}",
    )


async def run(port: int, timeout: float, reference: bool, *, probe=False) -> list[dict]:
    phrases = PHRASES.read_text(encoding="utf-8").splitlines()
    rows = []
    async with AsyncTcpClient("127.0.0.1", port) as client:
        await describe(client, reference, timeout)
        if probe:
            # Lifecycle checks only need one successful request and the correct catalog.
            return [await synthesize(client, "probe", (phrases[0],), timeout)]
        for index, phrase in enumerate(phrases, 1):
            rows.append(await synthesize(client, f"phrase-{index:02}", (phrase,), timeout))
        # Длинная первая фраза отделяется и озвучивается, даже пока вторая не закончена.
        first = phrases[-1] + " "
        prefix, suffix = phrases[0].split(" ", 1)
        rows.append(await synthesize(client, "stream", (first, prefix + " ", suffix), timeout))
        rows.append(await synthesize(client, "after-stream", (phrases[0],), timeout))

    async with AsyncTcpClient("127.0.0.1", port) as client:
        rows.append(
            await synthesize(client, "reconnect", (phrases[0],), timeout, default_voice=True)
        )
        if not reference:
            await reject_unknown_voice(client, timeout)
            await describe(client, reference, timeout)
    return rows


def compare(rows: list[dict], path: Path) -> None:
    reference = json.loads(path.read_text(encoding="utf-8"))

    def key(row: dict) -> tuple:
        return row["case"], row["text"], row["streaming"], row["rate_hz"]

    require(
        [key(row) for row in rows] == [key(row) for row in reference],
        "Отчёты содержат разные запросы или частоты дискретизации",
    )
    print("Разница с эталоном (текущий минус эталон):", file=sys.stderr)
    for row, base in zip(rows, reference, strict=True):
        print(
            f"{row['case']}: {row['duration_s'] - base['duration_s']:+.3f} с, "
            f"RMS {row['rms'] - base['rms']:+.4f}, "
            f"пик {row['peak'] - base['peak']:+.4f}, "
            f"ненулевых {100 * (row['nonzero_fraction'] - base['nonzero_fraction']):+.1f} п.п.",
            file=sys.stderr,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=10200)
    parser.add_argument("--timeout", type=float, default=30, help="Секунд на запрос")
    parser.add_argument("--probe", action="store_true", help="Проверить каталог и одну фразу")
    parser.add_argument("--reference", action="store_true", help="Допустить старый каталог")
    parser.add_argument("--output", help="Путь отчёта JSON или '-' для stdout")
    parser.add_argument("--compare", type=Path, help="Сравнить с сохранённым отчётом JSON")
    args = parser.parse_args()

    try:
        rows = asyncio.run(run(args.port, args.timeout, args.reference, probe=args.probe))
        if args.compare:
            compare(rows, args.compare)
        if args.output:
            report = json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
            if args.output == "-":
                sys.stdout.write(report)
            else:
                Path(args.output).write_text(report, encoding="utf-8")
    except (OSError, RuntimeError) as error:
        parser.exit(1, f"Smoke: {error}\n")
    print("Smoke: OK", file=sys.stderr)


if __name__ == "__main__":
    main()
