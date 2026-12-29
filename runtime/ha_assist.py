"""Private GigaEdge tool adapter for the native Home Assistant Assist API.

The gateway uses the credential for Assist and optional early voice lookup.
The model receives a filtered catalog and results of fixed native intents,
never the credential or a generic API.
"""
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import threading
import time
import diagnostics
from contextlib import contextmanager
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

URI = 'homeassistant://assist/context-snapshot'
HEAD = 'Live Context: An overview of the areas and the devices in this smart home:\n'
READ = 'homeassistant__GetLiveContext'
DOMAINS = frozenset('light switch climate fan humidifier cover valve media_player vacuum sensor binary_sensor scene script'.split())
ATTRIBUTES = frozenset('device_class unit_of_measurement brightness brightness_pct rgb_color color_temp_kelvin current_position temperature current_temperature temperature_unit humidity percentage volume_level is_volume_muted'.split())
ID = re.compile(r'[a-z0-9_]+\.[a-z0-9_]+\Z')
TARGET = {'name': {'type': 'string'}, 'area': {'type': 'string'},
          'domain': {'type': 'array', 'items': {'type': 'string'}}}
NUMBER = {'type': 'number'}
PERCENT = {'type': 'number', 'minimum': 0, 'maximum': 100}
TOOLS = {
    'intent__HassTurnOn': ({}, DOMAINS - {'sensor', 'binary_sensor'}),
    'intent__HassTurnOff': ({}, DOMAINS - {'sensor', 'binary_sensor', 'scene'}),
    'intent__HassSetPosition': ({'position': PERCENT}, {'cover', 'valve'}),
    'intent__HassStopMoving': ({}, {'cover', 'valve'}),
    'light__HassLightSet': ({'brightness': PERCENT, 'color': {'type': 'string'}, 'temperature': NUMBER}, {'light'}),
    'vacuum__HassVacuumStart': ({}, {'vacuum'}),
    'vacuum__HassVacuumReturnToBase': ({}, {'vacuum'}),
    'climate__HassClimateSetTemperature': ({'temperature': NUMBER}, {'climate'}),
    'fan__HassFanSetSpeed': ({'percentage': PERCENT}, {'fan'}),
    'humidifier__HassHumidifierSetpoint': ({'humidity': PERCENT}, {'humidifier'}),
    'media_player__HassSetVolume': ({'volume_level': PERCENT}, {'media_player'}),
    'media_player__HassMediaPlayerMute': ({}, {'media_player'}),
    'media_player__HassMediaPlayerUnmute': ({}, {'media_player'}),
}


HA_URL_ENV = 'PULSAR_HA_URL'
HA_TOKEN_ENV = 'PULSAR_HA_TOKEN'


class CatalogError(ValueError):
    """Retain only a local error category. The HA reply can contain private data."""
    def __init__(self, code, operation="websocket"):
        super().__init__(code)
        self.code = code
        self.operation = operation


def catalog_error(exc, operation):
    if isinstance(exc, CatalogError):
        return exc
    if isinstance(exc, TimeoutError) or type(exc).__name__ == 'WebSocketTimeoutException':
        code = 'HA_TIMEOUT'
    elif getattr(exc, 'status_code', None) in (401, 403):
        code = 'HA_AUTH' if exc.status_code == 401 else 'HA_DENIED'
    elif isinstance(exc, (ConnectionError, OSError)) or operation == 'websocket':
        code = 'HA_CONNECT'
    else:
        code = 'HA_REPLY'
    return CatalogError(code, operation)


class ConnectionNotConfigured(ValueError):
    pass


def valid_token(token):
    if not isinstance(token, str) or not token or len(token) > 8192 or not token.isascii() or any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in token):
        raise ValueError('HA credential unavailable')
    return token


def credential():
    return valid_token(os.environ.get('SUPERVISOR_TOKEN', ''))


def endpoint(url):
    # Only the HA origin, never an arbitrary path, credentials or redirect.
    if not isinstance(url, str) or not url or len(url) > 2048 or any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise ValueError('Invalid HA address')
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ('', '/') or parsed.query or parsed.fragment
            or '\\' in parsed.netloc or parsed.port == 0):
        raise ValueError('Invalid HA address')
    return parsed


def ipv4(value):
    addr = ipaddress.ip_address(value)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if (not isinstance(addr, ipaddress.IPv4Address) or addr.is_unspecified or addr.is_multicast
            or addr.is_link_local or addr == ipaddress.IPv4Address('255.255.255.255')):
        raise ValueError('Invalid Wyoming peer IP')
    return str(addr)


def default_gateways(path=Path('/proc/net/route')):
    # The Docker gateway can represent an arbitrary forwarded client. Never
    # treat it as the identity of HA, including for a manual override.
    result = set()
    for row in path.read_text().splitlines()[1:]:
        fields = row.split()
        if len(fields) >= 8 and fields[1] == '00000000' and fields[7] == '00000000':
            if int(fields[3], 16) & 2:
                result.add(str(ipaddress.IPv4Address(bytes.fromhex(fields[2])[::-1])))
    return result


def allowed_peer(url, override=''):
    # Wyoming currently binds IPv4 only. Pin exactly one concrete source at
    # startup; do not accept a subnet, ambiguous DNS or a forwarded header.
    if override:
        peer = ipv4(override)
    else:
        host = endpoint(url).hostname
        candidates = {ipv4(row[4][0]) for row in socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)}
        if len(candidates) != 1:
            raise ValueError('HA source IP ambiguous')
        peer = candidates.pop()
    if peer in default_gateways():
        raise ValueError('Shared gateway cannot identify HA')
    return peer


def peer_allowed(peer, allowed):
    if allowed is None:  # existing Supervisor-protected endpoint
        return True
    try:
        return bool(peer) and ipv4(peer[0]) == allowed
    except (ValueError, TypeError, IndexError):
        return False


def connection_settings(cfg, supervisor_token):
    """Select one connection without ever falling back from invalid explicit settings."""
    url = cfg.get('ha_url', '')
    token = cfg.get('ha_token', '')
    override = cfg.get('ha_allowed_ip', '')
    url, token, override = ('' if v is None else v for v in (url, token, override))
    if not all(isinstance(v, str) for v in (url, token, override)):
        raise ValueError('Invalid HA connection settings')
    if supervisor_token:
        check_private_port(valid_token(supervisor_token))
    if url or token or override:
        if not url or not token:
            raise ValueError('Both HA address and token required')
        parsed = endpoint(url)
        api = AssistCore(valid_token(token), url, supervisor_token)
        peer = None if supervisor_token else allowed_peer(parsed.geturl(), override)
        # Verify the actual filtered catalog (including admin-only exposure),
        # not just the presence of a token, before downloading/loading weights.
        api.snapshot()
        return {HA_URL_ENV: url, HA_TOKEN_ENV: token}, peer
    if not supervisor_token:
        raise ConnectionNotConfigured('HA connection is not configured')
    return {}, None


def check_private_port(token):
    """Never enable unauthenticated home control on a published Wyoming port."""
    conn = http.client.HTTPConnection('supervisor', timeout=5)
    try:
        conn.request('GET', '/addons/self/info', headers={'Authorization': 'Bearer ' + token})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError('Supervisor app info unavailable')
        result = json.loads(response.read(1024 * 1024))
        data = result['data']
        network = data['network']
        if data['host_network'] is not False or (network is not None and (not isinstance(network, dict) or network.get('10200/tcp') is not None)):
            raise ValueError('Wyoming host port must be disabled for Conversation')
    finally:
        conn.close()


def clean_text(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and not any(ord(c) < 32 for c in value)


def safe_value(value):
    if value is None or type(value) is bool or (type(value) in (int, float) and math.isfinite(value)):
        return True
    if isinstance(value, str):
        return clean_text(value)
    return isinstance(value, list) and len(value) <= 8 and all(type(x) in (int, float) and math.isfinite(x) for x in value)


class AssistCore:
    """One filtered native Assist API, via Supervisor or a configured HA origin."""
    def __init__(self, token=None, url=None, supervisor_token=None):
        if token is None:
            url = os.environ.get(HA_URL_ENV) or None
            if url is not None:
                token = os.environ.get(HA_TOKEN_ENV, '')
                supervisor_token = os.environ.get('SUPERVISOR_TOKEN') or None
            else:
                token = credential()
        self.token = valid_token(token)
        self.origin = endpoint(url) if url is not None else None
        self.supervisor_token = supervisor_token if self.origin is not None else self.token

    def _http(self, timeout):
        if self.origin is None:
            return http.client.HTTPConnection('supervisor', timeout=timeout)
        factory = http.client.HTTPSConnection if self.origin.scheme == 'https' else http.client.HTTPConnection
        return factory(self.origin.hostname, self.origin.port, timeout=timeout)

    @contextmanager
    def _session(self):
        import websocket
        if self.origin is None:
            address, host = 'ws://supervisor/core/websocket', 'supervisor'
        else:
            scheme = 'wss' if self.origin.scheme == 'https' else 'ws'
            address, host = scheme + '://' + self.origin.netloc + '/api/websocket', self.origin.hostname
        # Reject redirects; do not transmit the access token to another host.
        try:
            ws = websocket.create_connection(address, timeout=5, suppress_origin=True,
                                             http_no_proxy=[host], redirect_limit=0)
        except Exception as exc:
            raise catalog_error(exc, 'websocket') from None
        try:
            def recv():
                value = json.loads(ws.recv())
                if not isinstance(value, dict):
                    raise CatalogError('HA_REPLY')
                return value

            if recv().get('type') != 'auth_required':
                raise CatalogError('HA_REPLY')
            ws.send(json.dumps({'type': 'auth', 'access_token': self.token}))
            auth = recv().get('type')
            if auth != 'auth_ok':
                raise CatalogError('HA_AUTH' if auth == 'auth_invalid' else 'HA_REPLY')

            yield ws, recv
        finally:
            ws.close(timeout=0)

    @contextmanager
    def _connection(self):
        with self._session() as (ws, recv):
            def get(number, command):
                try:
                    ws.send(json.dumps({'id': number, 'type': command}))
                    result = recv()
                except Exception as exc:
                    raise catalog_error(exc, command) from None
                if result.get('id') != number or result.get('type') != 'result':
                    raise CatalogError('HA_REPLY', command)
                if result.get('success') is not True:
                    error = result.get('error')
                    code = error.get('code') if isinstance(error, dict) else None
                    if code in ('unauthorized', 'forbidden', 'not_allowed'):
                        raise CatalogError('HA_DENIED', command)
                    if code == 'unknown_command':
                        raise CatalogError('HA_UNSUPPORTED', command)
                    raise CatalogError('HA_REQUEST', command)
                if 'result' not in result:
                    raise CatalogError('HA_REPLY', command)
                return result['result']

            yield get

    def snapshot(self):
        operation = 'websocket'
        try:
            with self._connection() as get:
                operation = 'homeassistant/expose_entity/list'
                exposure = get(1, operation)['exposed_entities']
                entities = get(2, 'config/entity_registry/list')
                devices = get(3, 'config/device_registry/list')
                areas = get(4, 'config/area_registry/list')
                states = get(5, 'get_states')
                operation = 'catalog'
                return catalog(exposure, entities, devices, areas, states)
        except CatalogError:
            raise
        except Exception as exc:
            raise catalog_error(exc, operation) from None

    def list_areas(self):
        with self._connection() as get:
            return area_index(get(1, 'config/area_registry/list'))

    def room(self, context):
        with self._connection() as get:
            entities = get(1, 'config/entity_registry/list')
            devices = get(2, 'config/device_registry/list')
            areas = get(3, 'config/area_registry/list')
        return source_room(context, entities, devices, areas)

    def intent(self, name, slots, context):
        if self.supervisor_token:
            check_private_port(self.supervisor_token)
        body = {'name': name, 'data': slots, 'language': 'ru', 'assistant': 'conversation'}
        for key in ('device_id', 'satellite_id'):
            value = context.get(key)
            if clean_text(value):
                body[key] = value
        conn = self._http(timeout=8)
        try:
            conn.request('POST', '/core/api/intent/handle' if self.origin is None else '/api/intent/handle', json.dumps(body),
                         {'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError('HA intent failed')
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError('HA response too large')
            result = json.loads(raw)
            if not isinstance(result, dict) or result.get('response_type') not in ('action_done', 'query_answer'):
                raise ValueError('HA rejected the intent')
            return result
        finally:
            conn.close()


def area_index(areas):
    """Expose just stable IDs and display names. An invalid reply is not a deletion."""
    if not isinstance(areas, list) or any(
            not isinstance(a, dict) or not clean_text(a.get('area_id'))
            or not clean_text(a.get('name')) for a in areas):
        raise CatalogError('HA_REPLY', 'config/area_registry/list')
    return {a['area_id']: a['name'] for a in areas}


def source_room(context, entities, devices, areas):
    """Use only the source satellite/device's configured HA area."""
    device_map = {x['id']: x for x in devices}
    area_map = {x['area_id']: x for x in areas}
    satellite = context.get('satellite_id')
    device = context.get('device_id')
    entry = next((e for e in entities if clean_text(satellite) and
                  e['entity_id'] == satellite and satellite.startswith('assist_satellite.')), {})
    # The satellite entity's area override takes precedence over its device.
    area_id = entry.get('area_id')
    device_id = entry.get('device_id') or device
    seen = set()
    while not area_id and clean_text(device_id) and device_id not in seen:
        seen.add(device_id)
        row = device_map.get(device_id, {})
        area_id = row.get('area_id')
        device_id = row.get('via_device_id')
    name = area_map.get(area_id, {}).get('name')
    return name if clean_text(name) and len(name.encode('utf-8')) <= 1024 else ''


def catalog(exposure, entities, devices, areas, states):
    """Fail closed; only explicitly exposed, live entities enter the model's view."""
    if not isinstance(exposure, dict) or not all(isinstance(v, list) for v in (entities, devices, areas, states)):
        raise ValueError('Invalid HA catalog')
    entity_map = {x['entity_id']: x for x in entities}
    device_map = {x['id']: x for x in devices}
    area_map = {x['area_id']: x for x in areas}
    rows = []
    for state in states:
        ident = state['entity_id']
        if not isinstance(ident, str) or not ID.fullmatch(ident):
            continue
        domain = ident.split('.')[0]
        if domain not in DOMAINS or exposure.get(ident, {}).get('conversation') is not True:
            continue
        entry = entity_map.get(ident, {})
        if entry.get('disabled_by') or entry.get('hidden_by'):
            continue
        attrs = state.get('attributes', {})
        name = attrs.get('friendly_name') or entry.get('name') or entry.get('original_name') or ident.split('.')[1]
        if not clean_text(name):
            continue
        area_id = entry.get('area_id') or device_map.get(entry.get('device_id'), {}).get('area_id')
        if not area_id:
            device = device_map.get(entry.get('device_id'), {})
            seen = set()
            while device.get('via_device_id') in device_map and device['via_device_id'] not in seen:
                seen.add(device['via_device_id'])
                device = device_map[device['via_device_id']]
                if area_id := device.get('area_id'):
                    break
        area_entry = area_map.get(area_id, {})
        area = area_entry.get('name')
        value = state.get('state', 'unknown')
        row = {'id': ident, 'name': name, 'domain': domain, 'state': value if clean_text(value) else 'unknown',
               'area': area if clean_text(area) else '',
               'aliases': list(dict.fromkeys(a for a in [*(entry.get('aliases') or []), entry.get('name')] if clean_text(a) and a != name)),
               'area_aliases': [a for a in (area_entry.get('aliases') or []) if clean_text(a) and a != area],
               'attributes': {k: v for k, v in attrs.items() if k in ATTRIBUTES and safe_value(v)}}
        if domain == 'light' and type(attrs.get('brightness')) is int and 0 <= attrs['brightness'] <= 255:
            brightness = attrs['brightness']
            row['attributes']['brightness_pct'] = str(max(1, round(brightness / 255 * 100)) if brightness else 0)
        rows.append(row)
    return rows


def domains_arg(value):
    if value is None:
        return []
    value = [value] if isinstance(value, str) else value
    if not isinstance(value, list) or not value or any(not isinstance(x, str) or x not in DOMAINS for x in value):
        raise ValueError('Invalid domain')
    return value


def targets(rows, args):
    names = args.get('name', '')
    area = args.get('area', '')
    domains = domains_arg(args.get('domain'))
    if ('name' in args and not clean_text(names)) or ('area' in args and not clean_text(area)):
        raise ValueError('Invalid target')
    return [r for r in rows if (not names or names.casefold() in {r['name'].casefold(), *(a.casefold() for a in r['aliases'])})
            and (not area or area.casefold() in {r['area'].casefold(), *(a.casefold() for a in r['area_aliases'])}) and (not domains or r['domain'] in domains)]


def context_text(rows):
    # JSON scalars are also YAML scalars, including strings such as 'on' and 'off'.
    def q(value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    result = []
    for r in rows:
        if r['domain'] == 'script':
            continue
        names = ', '.join([r['name'], *r['aliases']])
        result.extend((f"- names: {q(names)}", f"  domain: {r['domain']}", f"  state: {q(r['state'])}"))
        if r['area']:
            area_names = ', '.join([r['area'], *r['area_aliases']])
            result.append(f"  areas: {q(area_names)}")
        if r['attributes']:
            result.append('  attributes:')
            result.extend(f'    {k}: {q(v)}' for k, v in r['attributes'].items())
    text = HEAD + '\n'.join(result or ['[]']) + '\n'
    if len(text.encode()) > 262144:
        raise ValueError('HA catalog too large')
    return text


def schema(name, properties, title=None):
    return {'name': name, 'title': title or name.split('__')[-1], 'description': title or name.split('__')[-1],
            'inputSchema': {'type': 'object', 'properties': properties, 'additionalProperties': False}}


class Adapter:
    def __init__(self, api):
        self.api = api
        self.context = {}
        self.authorized = False
        self.generation = 0
        self.write_lock = threading.Lock()
        self.trace = None

    def begin(self, context):
        self.generation += 1
        self.context = dict(context)
        self.trace = diagnostics.current()
        self.authorized = True

    def end(self):
        self.trace = None
        self.authorized = False
        self.generation += 1
        self.context = {}

    def _snapshot(self):
        with diagnostics.ha_wait(self.api):
            return self.api.snapshot()

    def tools(self):
        rows = self._snapshot()
        return [schema(READ, TARGET), *(schema(n, {**TARGET, **extra}) for n, (extra, _) in TOOLS.items()),
                *(schema('script__' + r['id'].split('.')[1], {}, r['name']) for r in rows if r['domain'] == 'script')]

    def call(self, name, args):
        if not isinstance(args, dict):
            raise ValueError('Invalid tool arguments')
        if name == READ:
            if set(args) - TARGET.keys():
                raise ValueError('Unknown read arguments')
            rows = targets(self._snapshot(), args)
            if args and not rows:
                raise ValueError('No matching exposed entities')
            return {'result': context_text(rows)}
        with self.write_lock:
            return self.write(name, args)

    def write(self, name, args):
        if not self.authorized:
            raise ValueError('No active conversation')
        generation, context = self.generation, self.context

        def execute(intent, slots):
            if not self.authorized or self.generation != generation:
                raise ValueError('Conversation ended')
            trace = diagnostics.current()
            start = time.monotonic()
            try:
                with diagnostics.ha_wait(self.api):
                    return self.api.intent(intent, slots, context)
            except Exception as exc:
                if trace:
                    trace.fields['действие HA'] = diagnostics.code(exc)
                raise
            finally:
                if trace:
                    trace.add('выполнение HA', time.monotonic()-start)

        rows = self._snapshot()  # refresh exposure immediately before every write
        if isinstance(name, str) and name.startswith('script__'):
            matches = [r for r in rows if r['domain'] == 'script' and name == 'script__' + r['id'].split('.')[1]]
            if args or len(matches) != 1:
                raise ValueError('Script not exposed')
            r = matches[0]
            args = {'name': r['name'], 'domain': ['script']}
            if r['area']:
                args['area'] = r['area']
            if len(targets(rows, args)) != 1:
                raise ValueError('Ambiguous script')
            execute('HassTurnOn', args)
            return {'result': {}}
        if name not in TOOLS:
            raise ValueError('Unknown intent')
        extra, allowed = TOOLS[name]
        if set(args) - (TARGET.keys() | extra.keys()):
            raise ValueError('Unknown intent arguments')
        if not (args.get('name') or args.get('area') or args.get('domain')):
            raise ValueError('Missing target')
        for key, spec in extra.items():
            if key not in args:
                continue
            val = args[key]
            if spec['type'] == 'string':
                if not clean_text(val):
                    raise ValueError('Invalid text argument')
            elif type(val) not in (int, float) or not math.isfinite(val) or not spec.get('minimum', -10000) <= val <= spec.get('maximum', 10000):
                raise ValueError('Invalid numeric argument')
        rows = targets(rows, args)
        if not rows or any(r['domain'] not in allowed for r in rows):
            raise ValueError('Target not exposed or unsupported')
        # General intents can otherwise match a same-name entity outside the
        # model vocabulary. Narrow their domain to the verified catalog.
        if name.startswith('intent__'):
            args = dict(args, domain=sorted({r['domain'] for r in rows}))
        return execute(name.split('__', 1)[1], args)

    def dispatch(self, method, params):
        if method == 'initialize':
            return {'protocolVersion': params.get('protocolVersion', '2025-11-25'),
                    'capabilities': {'tools': {}, 'resources': {}}, 'serverInfo': {'name': 'pulsar-assist', 'version': '1'}}
        if method == 'ping':
            return {}
        if method == 'tools/list':
            return {'tools': self.tools()}
        if method == 'resources/list':
            return {'resources': [{'uri': URI, 'name': 'Assist context', 'mimeType': 'text/plain'}]}
        if method == 'resources/templates/list':
            return {'resourceTemplates': []}
        if method == 'resources/read' and params.get('uri') == URI:
            return {'contents': [{'uri': URI, 'mimeType': 'text/plain', 'text': context_text(self._snapshot())}]}
        if method == 'tools/call':
            trace = self.trace
            start = time.monotonic()
            outcome = 'OK'
            kind = 'неизвестно'
            try:
                name = params.get('name')
                if isinstance(name, str):
                    kind = ('чтение' if name == READ else 'сценарий' if name.startswith('script__')
                            else name if name in TOOLS else 'неизвестно')
                with diagnostics.bind(trace):
                    value = self.call(name, params.get('arguments', {}))
                return {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}], 'isError': False}
            except Exception as exc:
                outcome = diagnostics.code(exc)
                # No credentials, device names, input or traceback in logs/external errors.
                return {'content': [{'type': 'text', 'text': 'Команда недоступна или отклонена Home Assistant.'}], 'isError': True}
            finally:
                if trace:
                    trace.tool(kind, outcome, time.monotonic()-start)
        raise ValueError('Unsupported adapter request')


class LocalAdapter:
    """Loopback only, ephemeral port and per-worker random token; never ingress."""
    def __init__(self, api):
        self.adapter = Adapter(api)
        self.catalog_failure = None
        self.secret = secrets.token_urlsafe(32)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(10)

            def respond(self, code, payload=None):
                body = b'' if payload is None else json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_POST(self):
                if self.path != '/assist' or not compare_digest(self.headers.get('Authorization', '').encode(), ('Bearer ' + owner.secret).encode()):
                    self.respond(401)
                    return
                try:
                    length = int(self.headers.get('Content-Length', 0))
                    if not 0 < length <= 65536:
                        raise ValueError('Request too large')
                    message = json.loads(self.rfile.read(length))
                    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
                        raise ValueError('Bad request')
                    if 'id' not in message:
                        self.respond(202)
                        return
                    ident = message['id']
                    try:
                        result = owner.adapter.dispatch(message.get('method'), message.get('params') or {})
                        response = {'jsonrpc': '2.0', 'id': ident, 'result': result}
                    except Exception as exc:
                        if message.get('method') in ('tools/list', 'resources/read'):
                            # Never retain the exception object, its traceback or the request.
                            safe = catalog_error(exc, 'catalog')
                            owner.catalog_failure = (safe.code, safe.operation)
                        response = {'jsonrpc': '2.0', 'id': ident, 'error': {'code': -32000, 'message': 'Assist unavailable'}}
                    self.respond(200, response)
                except (ValueError, TypeError, OSError):
                    self.close_connection = True
                    try:
                        self.respond(400)
                    except OSError:
                        pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .1}, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}/assist'

    def close(self):
        self.adapter.end()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
