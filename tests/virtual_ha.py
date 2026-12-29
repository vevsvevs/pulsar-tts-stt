"""Isolated fixture exposing HA's actual REST/WS contract over loopback.

The pinned SDK virtual house stores all state; no requests go to a real HA.
"""
import base64
import hashlib
import json
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, '/fixture')
import house
from ha_assist import catalog, source_room

TOKEN = 'pulsar-test'


class VirtualAPI:
    def __init__(self):
        self.house = house.House(Path('/fixture/houses'), 'lake_house')

    def documents(self):
        exposure, entries, states, areas = {}, [], [], {}
        with self.house.lock:
            for spec in self.house.entities() + [s for s in self.house.scenarios if s['domain'] == 'script']:
                domain = spec['domain']
                ident = f"{domain}.{spec['id'] if domain in ('script','scene') else spec['device_id']}"
                area = spec.get('area', '')
                area_id = area.casefold()
                if area:
                    areas[area_id] = {'area_id': area_id, 'name': area}
                exposure[ident] = {'conversation': True}
                entries.append({'entity_id': ident, 'name': spec['name'], 'area_id': area_id, 'aliases': []})
                value, attrs = ('unknown', {}) if domain in ('scene', 'script') else house.entity(spec, self.house.values[spec['device_id']])
                states.append({'entity_id': ident, 'state': value, 'attributes': attrs})
        exposure['switch.secret'] = {'conversation': False}
        states.append({'entity_id': 'switch.secret', 'state': 'on', 'attributes': {'friendly_name': 'NEVER_EXPOSE'}})
        # Simulate two Assist satellites with different device/area bindings.
        devices = [{'id': 'voice-bath', 'area_id': 'ванная'},
                   {'id': 'voice-other', 'area_id': 'кухня'}]
        entries.append({'entity_id': 'assist_satellite.bath', 'device_id': 'voice-bath'})
        return exposure, entries, devices, list(areas.values()), states

    def snapshot(self):
        return catalog(*self.documents())

    def room(self, context):
        _, entities, devices, areas, _ = self.documents()
        return source_room(context, entities, devices, areas)

    def intent(self, name, slots, context):
        matches = [key for key in house.TOOLS if key.endswith('__' + name)]
        if len(matches) != 1:
            raise ValueError('Unknown native intent')
        # The test fixture accepts precisely these native intents, with the
        # same target semantics as its published MCP fixture.
        return self.house.call(matches[0], slots)


def start(api, port=0):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *_):
            pass
        def reply(self, status, body):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        def auth(self):
            return self.headers.get('Authorization') == 'Bearer ' + TOKEN
        def do_GET(self):
            if self.path in ('/core/websocket', '/api/websocket'):
                return self.websocket()
            if self.path == '/test/state':
                return self.reply(200, api.house.values)
            if self.path == '/addons/self/info' and self.auth():
                return self.reply(200, {'data': {'name':'Pulsar TTS/STT test', 'slug':'pulsar-test', 'host_network': False,'network': {'10200/tcp': None}, 'options': {}}})
            if self.path == '/core/api/config/config_entries/entry?domain=wyoming' and self.auth():
                return self.reply(200, [])
            self.reply(404, {})
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path == '/test/reset':
                api.house.reset()
                return self.reply(200, {})
            if not self.auth():
                return self.reply(401, {})
            if self.path == '/discovery':
                return self.reply(200, {'data': {'uuid': 'a'*32}})
            if self.path == '/addons/self/options' and body == {'options': {}}:
                return self.reply(200, {'result': 'ok', 'data': {}})
            if self.path not in ('/core/api/intent/handle', '/api/intent/handle') or body.get('assistant') != 'conversation':
                return self.reply(403, {})
            try:
                return self.reply(200, api.intent(body['name'], body['data'], body))
            except ValueError:
                return self.reply(200, {'response_type':'error'})
        def websocket(self):
            key = self.headers['Sec-WebSocket-Key']
            accept = base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101)
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Sec-WebSocket-Accept', accept)
            self.end_headers()
            self.close_connection = True
            def send(message):
                raw = json.dumps(message).encode()
                n = len(raw)
                head = bytes([0x81, n]) if n < 126 else (b'\x81\x7e'+struct.pack('!H',n) if n < 65536 else b'\x81\x7f'+struct.pack('!Q',n))
                self.wfile.write(head+raw)
                self.wfile.flush()
            def recv():
                head = self.rfile.read(2)
                if len(head)!=2 or head[0]&15 == 8:
                    return None
                size = head[1]&127
                if size == 126:
                    size = struct.unpack('!H',self.rfile.read(2))[0]
                elif size == 127:
                    size = struct.unpack('!Q',self.rfile.read(8))[0]
                mask = self.rfile.read(4)
                raw = self.rfile.read(size)
                return json.loads(bytes(x^mask[i%4] for i,x in enumerate(raw)))
            send({'type':'auth_required','ha_version':'2026.12.3'})
            auth = recv()
            if not auth or auth.get('type') != 'auth' or auth.get('access_token') != TOKEN:
                send({'type':'auth_invalid'}); return
            send({'type':'auth_ok','ha_version':'2026.12.3'})
            try:
                while (message := recv()) is not None:
                    exposure, entries, devices, areas, states = api.documents()
                    if message['type'] == 'ping':
                        send({'id':message['id'],'type':'pong'})
                        continue
                    if message['type'] in ('subscribe_events','subscribe_entities','unsubscribe_events'):
                        send({'id':message['id'],'type':'result','success':True,'result':None})
                        if message['type'] == 'subscribe_entities':
                            initial = {s['entity_id']: {'s':s['state'],'a':s['attributes']} for s in states
                                       if s['entity_id'] in message['entity_ids']}
                            send({'id':message['id'],'type':'event','event':{'a':initial}})
                        continue
                    result = {'homeassistant/expose_entity/list': {'exposed_entities': exposure}, 'config/entity_registry/list': entries, 'config/device_registry/list': devices, 'config/area_registry/list': areas, 'get_states': states}[message['type']]
                    send({'id':message['id'],'type':'result','success':True,'result':result})
            except (OSError, KeyError, ValueError):
                return
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


if __name__ == '__main__':
    api = VirtualAPI()
    server = start(api, 80)
    print('Isolated HA test fixture ready', flush=True)
    threading.Event().wait()
