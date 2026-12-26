"""Supervisor discovery and targeted Wyoming configuration refresh.

No additional Supervisor permissions, no HA storage access. The discovery UUID
belongs to this app; Core's public config-entry list currently exposes its title
and entry ID rather than the UUID. A binding is saved only for an unambiguous
Supervisor-created entry with the app's exact name.
"""
import asyncio
import http.client
import json
import logging
import os
import re
import socket
from pathlib import Path

LOG = logging.getLogger('pulsar.discovery')
STATE = Path('/data/wyoming-discovery.json')
UUID = re.compile(r'[0-9a-f]{32}')
ENTRY = re.compile(r'[0-9a-zA-Z_-]{8,64}')


def request(token, method, path, body=None):
    conn = http.client.HTTPConnection('supervisor', timeout=5)
    try:
        conn.request(method, path, None if body is None else json.dumps(body),
                     {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        response = conn.getresponse()
        payload = response.read(4 * 1024 * 1024 + 1)
        if response.status != 200 or len(payload) > 4 * 1024 * 1024:
            raise OSError(f'HA API HTTP {response.status}')
        return json.loads(payload) if payload else None
    finally:
        conn.close()


def capabilities(info):
    # Only advertised services/names/voices, never thread/idle/gain settings.
    return {key: sorted((str(p.get('name', '')),
                         sorted(str(v.get('name', '')) for v in (p.get('voices') or [])))
                        for p in (info.get(key) or []))
            for key in ('tts', 'asr', 'handle')}


def read_state(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path, value):
    tmp = path.with_suffix('.tmp')
    try:
        with tmp.open('w') as stream:
            json.dump(value, stream, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def sync_once(token, info, state=STATE, call=request):
    app = call(token, 'GET', '/addons/self/info')['data']
    name, slug = app['name'], app['slug']
    if not all(isinstance(x, str) and x for x in (name, slug)):
        raise ValueError('Missing app identity')
    host = socket.gethostname().replace('_', '-')
    data = call(token, 'POST', '/discovery',
                {'service': 'wyoming', 'config': {'uri': f'tcp://{host}:10200'}})
    uuid = str(data['data']['uuid']).replace('-', '').lower()
    if not UUID.fullmatch(uuid):
        raise ValueError('Invalid discovery UUID')
    signature = json.loads(json.dumps(capabilities(info)))
    previous = read_state(state)
    same_app = previous.get('slug') == slug and previous.get('uuid') == uuid
    if same_app and previous.get('capabilities') == signature:
        return 'unchanged'

    rows = call(token, 'GET', '/core/api/config/config_entries/entry?domain=wyoming')
    if not isinstance(rows, list):
        raise ValueError('Invalid config entry list')
    entries = [e for e in rows if e.get('domain') == 'wyoming' and e.get('source') == 'hassio'
               and not e.get('disabled_by') and ENTRY.fullmatch(str(e.get('entry_id', '')))]
    # Prefer the exact discovery identity whenever Core exposes it, otherwise
    # use a previously verified binding (including after a user rename).
    matches = [e for e in entries if str(e.get('unique_id', '')).replace('-', '').lower() == uuid]
    if not matches and same_app:
        matches = [e for e in entries if e['entry_id'] == previous.get('entry_id')]
    if not matches:
        # Discovery creates the entry with this exact Supervisor name.
        # Never choose an arbitrary Wyoming entry or a partial name.
        matches = [e for e in entries if e.get('title') == name and not e.get('unique_id')]
    if len(matches) != 1:
        return 'unbound'
    entry = matches[0]['entry_id']
    result = call(token, 'POST', f'/core/api/config/config_entries/entry/{entry}/reload', {})
    if not isinstance(result, dict) or result.get('require_restart') is not False:
        raise OSError('HA did not confirm entry reload')
    save_state(state, {'slug': slug, 'uuid': uuid, 'entry_id': entry, 'capabilities': signature})
    return 'reloaded'


async def synchronize(token, info):
    for attempt in range(3):
        try:
            result = await asyncio.to_thread(sync_once, token, info)
            if result == 'reloaded':
                LOG.warning('Конфигурация Wyoming приложения обновлена')
            elif result == 'unbound':
                LOG.warning('Wyoming: собственная запись ещё не обнаружена однозначно; автоматическая перезагрузка пропущена')
            return
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
            if attempt == 2:
                LOG.warning('Wyoming: синхронизация недоступна (%s)', type(exc).__name__)
            else:
                await asyncio.sleep(3)
