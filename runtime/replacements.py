"""Literal, one-pass STT corrections from HA options and an optional JSON file."""

import json
import re
from pathlib import Path

FILE = Path("/config/stt-replacements.json")


def normalize(text):
    return " ".join(text.lower().replace("ё", "е").split())


def rules(rows, origin):
    if not isinstance(rows, list):
        print(f"Pulsar STT · {origin} · ожидался список замен")
        return {}
    result = {}
    for number, row in enumerate(rows, 1):
        if isinstance(row, dict):
            source = row.get("heard")
            target = row.get("replace_with")
            if isinstance(source, str) and isinstance(target, str):
                key = normalize(source)
                if key and target.strip():
                    result.setdefault(key, target.strip())
                    continue
        print(f"Pulsar STT · {origin} · пропущена некорректная замена №{number}")
    return result


def build(rows, path=FILE):
    # The browser-owned configuration contains the migrated effective list.
    if path == FILE and Path("/data/pulsar-settings.json").is_file():
        path = Path("/data/.no-legacy-stt-replacements")
    table = {}
    try:
        if path.is_file():
            with path.open(encoding="utf-8-sig") as stream:
                table = rules(json.load(stream), path.name)
    except (OSError, ValueError, RecursionError):
        print(f"Pulsar STT · не удалось прочитать {path.name} · проверьте JSON")
    table.update(rules(rows, "Home Assistant"))
    if not table:
        return lambda text: text

    def literal(key):
        return r"\s+".join(re.escape(word).replace("е", "[её]") for word in key.split())

    alternatives = "|".join(literal(k) for k in sorted(table, key=len, reverse=True))
    pattern = re.compile(r"(?<!\w)(?:" + alternatives + r")(?!\w)", re.IGNORECASE)
    print("Pulsar STT · активных замен", len(table))

    def apply(text):
        return pattern.sub(lambda m: table.get(normalize(m[0]), m[0]), text)

    return apply

