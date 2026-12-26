"""One application-owned configuration; import legacy Supervisor/Docker options until first save."""
import ipaddress
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

LEGACY = Path('/data/options.json')
CONFIG = Path('/data/pulsar-settings.json')
LEGACY_REPLACEMENTS = Path('/config/stt-replacements.json')
VOICES = ('Alisa', 'GigaEdge · женский', 'GigaEdge · мужской')
STT_MODELS = tuple(f'GigaAM v{generation} {kind}' for generation in (3, 4)
                   for kind in ('CTC', 'E2E CTC', 'RNN-T', 'E2E RNN-T'))
MODES = ('Оригинал', 'Пересчёт · 48 000 Гц')
from frontend_contract import DEFAULTS as FRONTEND_DEFAULTS, KEYS as FRONTEND_KEYS, PROVIDERS
DEFAULTS = dict(tts=True, threads=1, tts_idle=0, tts_model='Alisa', mode=MODES[0],
                **FRONTEND_DEFAULTS,
                frontend_pulsar_rules=True, stt=False, stt_threads=2, stt_idle=0,
                stt_model=STT_MODELS[0], stt_replacements=[], conversation=False,
                conversation_threads=2, conversation_idle=1, ha_url='', ha_token='',
                ha_allowed_ip='')


class SettingsError(ValueError):
    pass


def read(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SettingsError(f'Не удалось прочитать {path.name}') from exc
    if not isinstance(value, dict):
        raise SettingsError(f'{path.name}: ожидается объект JSON')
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


def validate(value, *, legacy=False):
    if not isinstance(value, dict):
        raise SettingsError('Ожидается объект настроек')
    old_homographs = ('frontend_homograph_rules', 'frontend_homograph_model')
    unknown = set(value) - DEFAULTS.keys() - set(old_homographs)
    if unknown and not legacy:
        raise SettingsError('Неизвестный параметр')
    out = {**DEFAULTS, **{k: v for k, v in value.items() if k in DEFAULTS}}
    # Import an earlier two-selector experiment, if ever saved.
    if 'frontend_foreign' not in value:
        out['frontend_foreign'] = out['frontend_normalizer']
    for name in ('frontend_yo','frontend_dictionary'):
        if name not in value: out[name] = out['frontend_stress']
    # A previous seven-selector candidate may have mixed rules and model.
    # Its chosen classifier takes priority and brings its own rules/variants.
    if any(k in value and value[k] not in PROVIDERS for k in old_homographs):
        raise SettingsError('Омографы: неизвестный вариант')
    if 'frontend_homographs' not in value:
        out['frontend_homographs'] = value.get(old_homographs[1], value.get(old_homographs[0], out['frontend_stress']))
    if legacy:
        if 'threads' not in value and 'TTS_THREADS' in os.environ:
            try: out['threads'] = int(os.environ['TTS_THREADS'])
            except ValueError: pass
        out['mode'] = {
            'native': MODES[0], 'original': MODES[0], 'Оригинал · 22 050 Гц': MODES[0],
            'resample48': MODES[1], 'hybrid': MODES[1], 'flashsr48': MODES[1],
            'Гибрид FlashSR · 48 000 Гц': MODES[1], 'Пересчёт без нейросети · 48 000 Гц': MODES[1],
        }.get(out['mode'], out['mode']) if isinstance(out['mode'], str) else out['mode']
        out['tts_model'] = dict(alisa=VOICES[0], gigaedge_female=VOICES[1],
                                gigaedge_male=VOICES[2]).get(out['tts_model'], out['tts_model']) if isinstance(out['tts_model'], str) else out['tts_model']
        if isinstance(out['stt_model'], str):
            aliases = {}
            for generation in (3, 4):
                for code, label in zip(('ctc','e2e_ctc','rnnt','e2e_rnnt'),
                                       STT_MODELS[(generation-3)*4:(generation-2)*4]):
                    aliases[f'v{generation}_{code}'] = label
                    if generation == 3: aliases[code] = label
            out['stt_model'] = aliases.get(out['stt_model'], out['stt_model'])
        for k in ('ha_url', 'ha_token', 'ha_allowed_ip'):
            if out[k] is None: out[k] = ''
    for k in ('tts', 'stt', 'conversation', 'frontend_pulsar_rules'):
        boolean(out, k, DEFAULTS[k])
    for k in ('threads', 'stt_threads', 'conversation_threads'):
        integer(out, k, DEFAULTS[k], 1, 16)
    for k in ('tts_idle', 'stt_idle', 'conversation_idle'):
        integer(out, k, DEFAULTS[k], 0, 1440)
    for k, options in (('mode', MODES), ('tts_model', VOICES), ('stt_model', STT_MODELS),
                       *((name, PROVIDERS) for name in FRONTEND_KEYS)):
        if out[k] not in options:
            raise SettingsError(f'{k}: неизвестный вариант')
    for k in ('ha_url', 'ha_token', 'ha_allowed_ip'):
        if not isinstance(out[k], str) or len(out[k]) > 8192 or any(ord(c) < 32 or ord(c) == 127 for c in out[k]):
            raise SettingsError(f'{k}: недопустимое значение')
    if out['ha_url']:
        try:
            url = urlsplit(out['ha_url'])
            if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError()
            url.port
        except ValueError as exc:
            raise SettingsError('Некорректный адрес Home Assistant') from exc
    if not legacy and bool(out['ha_url']) != bool(out['ha_token']):
        raise SettingsError('Для прямого подключения необходимы адрес и токен Home Assistant')
    if out['ha_token'] and (not out['ha_token'].isascii() or any(c.isspace() for c in out['ha_token'])):
        raise SettingsError('Недопустимый токен Home Assistant')
    if out['ha_allowed_ip']:
        try: ipaddress.IPv4Address(out['ha_allowed_ip'])
        except ValueError as exc: raise SettingsError('Ожидается IPv4-адрес Home Assistant') from exc
    rows = out['stt_replacements']
    if not isinstance(rows, list) or len(rows) > 2000:
        raise SettingsError('Список замен STT: не более 2000 строк')
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {'heard', 'replace_with'} or
                any(not isinstance(v, str) or not v.strip() or len(v) > 1024 or
                    any(ord(c) < 32 for c in v) for v in row.values())):
            raise SettingsError('В каждой замене STT необходимы две непустые строки')
    return out


def load(path=None):
    if path is not None:
        return read(Path(path))
    if CONFIG.exists():
        return validate(read(CONFIG))
    value = read(LEGACY)
    if LEGACY_REPLACEMENTS.is_file():
        from replacements import rules
        try:
            rows = json.loads(LEGACY_REPLACEMENTS.read_text(encoding='utf-8-sig'))
            table = rules(rows, LEGACY_REPLACEMENTS.name)
            table.update(rules(value.get('stt_replacements', []), 'Home Assistant'))
            value['stt_replacements'] = [{'heard': k, 'replace_with': v} for k, v in table.items()]
        except (ValueError, OSError):
            print('Pulsar STT · не удалось импортировать старые замены')
    return validate(value, legacy=True)


def save(value, path=None):
    path = CONFIG if path is None else Path(path)
    value = validate(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.pulsar-settings-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(dfd)
        finally: os.close(dfd)
    finally:
        Path(name).unlink(missing_ok=True)
    return value


def public(value):
    return {**{k: v for k, v in value.items() if k != 'ha_token'},
            'ha_token_set': bool(value.get('ha_token'))}
