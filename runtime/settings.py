"""Configuration shared by the lightweight gateway and model workers."""

import json
from pathlib import Path


class SettingsError(ValueError):
    pass


def load(path=Path('/data/options.json')):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SettingsError(f'Не удалось прочитать {path}: {exc}') from exc
    if not isinstance(value, dict):
        raise SettingsError(f'{path}: ожидается объект JSON')
    return value


def boolean(settings, name, default):
    value = settings.get(name, default)
    if type(value) is not bool:
        raise SettingsError(f'{name}: ожидается true или false')
    return value


def integer(settings, name, default, lo, hi):
    value = settings.get(name, default)
    if type(value) is not int or not lo <= value <= hi:
        raise SettingsError(f'{name}: ожидается целое число от {lo} до {hi}')
    return value
