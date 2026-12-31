"""Application-owned configuration and safe import of Supervisor/Docker options."""
import http.client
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
from cpu_limits import MAX_THREADS, thread_limit
from gigaam import MODELS, ALIASES as STT_ALIASES, DEFAULT as STT_DEFAULT
STT_MODELS = tuple(MODELS)
THREAD_FIELDS = ('threads', 'stt_threads', 'conversation_threads')
MODES = ('Оригинал', 'Пересчёт · 48 000 Гц')
FRONTEND_CHOICES = {
    'gigaedge': dict(label='GigaEdge', hint='Штатная обработка текста GigaEdge.'),
    'ruaccent': dict(label='Mitrokun · RUAccent Small',
                     hint='Выбирает ударения по контексту. Требует больше памяти, чем Silero Stress.'),
    'silero': dict(label='Mitrokun · Silero Stress',
                   hint='Требует меньше памяти, чем RUAccent Small.'),
}
FRONTEND_PROFILES = tuple(FRONTEND_CHOICES)
DEFAULTS = dict(diagnostics=False, log_dialogues=False, log_tts_text=False, keep_models=True,
                tts=True, threads=1, tts_idle=0, tts_keep_processes=False, tts_model='Alisa', mode=MODES[0],
                frontend_profile='gigaedge', gigaedge_frontend_profile='gigaedge',
                stt=False, stt_threads=2, stt_idle=0, stt_keep_processes=False, stt_prepack=False,
                stt_model=STT_DEFAULT, stt_replacements=[], conversation=False,
                conversation_gender="auto", conversation_pronoun="formal",
                conversation_area_id="",
                conversation_threads=2, conversation_idle=1, ha_url='', ha_token='',
                ha_allowed_ip='')


class SettingsError(ValueError):
    pass


def agent_persona(cfg):
    gender = cfg['conversation_gender']
    if gender == 'auto':
        # Fallback for unrecognised voices or unavailable Assist diagnostics.
        gender = 'male' if cfg['tts'] and cfg['tts_model'] == 'GigaEdge · мужской' else 'female'
    return gender, cfg['conversation_pronoun']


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


def migrate_profile(value):
    """Translate saved settings only. Reject the old controls on API writes."""
    saved = dict(value)
    for field in ('conversation_room_cache', 'frontend_threads', 'frontend_yo', 'frontend_homographs',
                  'frontend_dictionary', 'frontend_stress', 'frontend_homograph_rules',
                  'frontend_homograph_model', 'frontend_pulsar_rules', 'frontend_unload_with_tts'):
        saved.pop(field, None)
    if saved.get('frontend_profile') == 'auto':
        saved['frontend_profile'] = DEFAULTS['frontend_profile']
    keys = ('frontend_normalizer', 'frontend_foreign', 'frontend_accent')
    if not any(k in saved for k in keys):
        return saved
    stages = tuple(saved.pop(k, default) for k, default in zip(keys, ('pulsar', 'pulsar', 'silero')))
    if 'frontend_profile' not in saved:
        # Legacy selections affected only Alisa. DEFAULTS keeps the native
        # GigaEdge pipeline until the user explicitly selects another one.
        for key, stage, allowed in zip(keys, stages, (('pulsar', 'gigaedge'),
                                                     ('pulsar', 'gigaedge'),
                                                     ('silero', 'ruaccent', 'gigaedge'))):
            if stage not in allowed:
                raise SettingsError(f'{key}: неизвестный вариант')
        saved['frontend_profile'] = {
            ('gigaedge', 'gigaedge', 'gigaedge'): 'gigaedge',
            ('pulsar', 'pulsar', 'silero'): 'silero',
            ('pulsar', 'pulsar', 'ruaccent'): 'ruaccent',
        }.get(stages, DEFAULTS['frontend_profile'])
    return saved


def validate(value, *, legacy=False):
    if not isinstance(value, dict):
        raise SettingsError('Ожидается объект настроек')
    if legacy:
        value = migrate_profile(value)
    unknown = set(value) - DEFAULTS.keys()
    if unknown and not legacy:
        raise SettingsError('Неизвестный параметр')
    out = {**DEFAULTS, **{k: v for k, v in value.items() if k in DEFAULTS}}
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
            out['stt_model'] = STT_ALIASES.get(out['stt_model'], out['stt_model'])
        for k in ('ha_url', 'ha_token', 'ha_allowed_ip'):
            if out[k] is None: out[k] = ''
    for k in ('tts', 'tts_keep_processes', 'stt', 'stt_keep_processes', 'stt_prepack', 'conversation',
              'keep_models', 'diagnostics', 'log_dialogues', 'log_tts_text'):
        boolean(out, k, DEFAULTS[k])
    for k in THREAD_FIELDS:
        integer(out, k, DEFAULTS[k], 1, MAX_THREADS)
    for k in ('tts_idle', 'stt_idle', 'conversation_idle'):
        integer(out, k, DEFAULTS[k], 0, 1440)
    for k, options in (('mode', MODES), ('tts_model', VOICES), ('stt_model', STT_MODELS),
                       ('conversation_gender', ('auto', 'female', 'male')),
                       ('conversation_pronoun', ('formal', 'informal')),
                       ('frontend_profile', FRONTEND_PROFILES), ('gigaedge_frontend_profile', FRONTEND_PROFILES)):
        if out[k] not in options:
            raise SettingsError(f'{k}: неизвестный вариант')
    for k in ('ha_url', 'ha_token', 'ha_allowed_ip'):
        if not isinstance(out[k], str) or len(out[k]) > 8192 or any(ord(c) < 32 or ord(c) == 127 for c in out[k]):
            raise SettingsError(f'{k}: недопустимое значение')
    # Existing installations may start without a binding. Only interactive
    # saves of an enabled agent require a selection from the live HA registry.
    area = out['conversation_area_id']
    if (not isinstance(area, str) or len(area) > 256 or area != area.strip()
            or any(not c.isprintable() for c in area)):
        raise SettingsError('Недопустимый идентификатор помещения')
    if out['ha_url']:
        try:
            url = urlsplit(out['ha_url'])
            if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError()
            url.port
        except ValueError as exc:
            raise SettingsError('Некорректный адрес Home Assistant') from exc
    if not legacy and out['ha_token'] and not out['ha_url']:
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


def supervisor_legacy_options(token):
    """Empty HA schema hides its JSON editor but filters options.json.

    The private self/info endpoint exposes the still-persisted old options;
    import them before writing our own config or resetting Supervisor.
    """
    conn = http.client.HTTPConnection('supervisor', timeout=5)
    try:
        conn.request('GET', '/addons/self/info', headers={'Authorization': 'Bearer ' + token})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError('Supervisor rejected self info')
        raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError('Supervisor response too large')
        value = json.loads(raw)['data']['options']
        if not isinstance(value, dict):
            raise ValueError('Invalid Supervisor options')
        # With an empty schema, Supervisor can no longer resolve old secret
        # references here. Do not silently overwrite such an installation.
        def unresolved(v):
            if isinstance(v, str): return v.startswith('!secret ')
            if isinstance(v, list): return any(map(unresolved, v))
            if isinstance(v, dict): return any(map(unresolved, v.values()))
            return False
        if unresolved(value):
            raise ValueError('Unresolved Supervisor secret')
        return value
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
        raise SettingsError('Не удалось импортировать прежние настройки Supervisor. Проверьте конфигурацию перед сохранением.') from exc
    finally:
        conn.close()


def effective(value, limit=None):
    """Limit runtime settings without rewriting a saved profile on startup."""
    limit = thread_limit() if limit is None else limit
    return {**value, **{key: min(value[key], limit) for key in THREAD_FIELDS}}


def check_threads(value, limit=None):
    limit = thread_limit() if limit is None else limit
    if any(value[key] > limit for key in THREAD_FIELDS):
        raise SettingsError(f'Превышено доступное число потоков CPU ({limit}). Обновите страницу и повторите выбор.')


def load(path=None, *, supervisor_token=None):
    if path is not None:
        return migrate_profile(read(Path(path)))
    if CONFIG.exists():
        return effective(validate(migrate_profile(read(CONFIG))))
    value = read(LEGACY)
    if not value and supervisor_token:
        value = supervisor_legacy_options(supervisor_token)
    if LEGACY_REPLACEMENTS.is_file():
        from replacements import rules
        try:
            rows = json.loads(LEGACY_REPLACEMENTS.read_text(encoding='utf-8-sig'))
            table = rules(rows, LEGACY_REPLACEMENTS.name)
            table.update(rules(value.get('stt_replacements', []), 'Home Assistant'))
            value['stt_replacements'] = [{'heard': k, 'replace_with': v} for k, v in table.items()]
        except (ValueError, OSError):
            print('Pulsar STT · не удалось импортировать старые замены')
    return effective(validate(value, legacy=True))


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


def forget_area(area_id, profile):
    """Clear only the deleted binding, preserving the saved thread limits and services."""
    saved = migrate_profile(read(CONFIG))
    if (saved.get('conversation_area_id') == area_id and
            all(saved.get(k, '') == profile[k] for k in ('ha_url', 'ha_token'))):
        save(dict(saved, conversation_area_id=''))


def migrate_supervised(value, token):
    """Persist the app configuration before clearing redundant Supervisor options.

    An empty schema filters the generated options.json, not persisted
    Supervisor options. Only this app's already imported options are reset,
    not its port mapping, boot configuration or other Supervisor settings.
    """
    if not token:
        return
    try:
        initial = not CONFIG.exists()
        if initial:
            save(value)
        if not initial and not LEGACY.exists():
            return
        conn = http.client.HTTPConnection('supervisor', timeout=5)
        try:
            conn.request('POST', '/addons/self/options', body='{"options":{}}',
                         headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
            response = conn.getresponse()
            result = json.loads(response.read(65536))
            if response.status != 200 or result.get('result') != 'ok':
                raise ValueError('Supervisor rejected options reset')
        finally:
            conn.close()
        # The Supervisor has acknowledged clearing its stored options. The
        # generated import file is now redundant; do not retain credentials
        # there until the next container start.
        LEGACY.unlink(missing_ok=True)
    except (OSError, ValueError, http.client.HTTPException, AttributeError):
        # Never clear the Supervisor before a successful durable save. A
        # failed migration must not stop speech services; retry next boot.
        print('Pulsar TTS/STT · не удалось убрать настройки Supervisor', flush=True)


def public(value):
    return {**{k: v for k, v in value.items() if k != 'ha_token'},
            'ha_token_set': bool(value.get('ha_token'))}
