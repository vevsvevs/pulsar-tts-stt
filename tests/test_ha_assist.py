"""No HA installation, token or model required; exercise the permission boundary."""
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

import diagnostics
from ha_assist import (Adapter, AssistCore, LocalAdapter, READ, catalog, context_text, check_private_port, source_room,
                       allowed_peer, connection_settings, default_gateways, endpoint, peer_allowed, ConnectionNotConfigured)


def data():
    ids = ['light.allowed', 'light.secret', 'script.allowed', 'script.secret']
    exposure = {ids[0]: {'conversation': True}, ids[1]: {'cloud.alexa': True},
                ids[2]: {'conversation': True}, ids[3]: {'conversation': False}}
    entries = [{'entity_id': i, 'name': i.split('.')[1], 'device_id': 'device', 'aliases': ['alias'] if i == ids[0] else []} for i in ids]
    states = [{'entity_id': i, 'state': 'off', 'attributes': {'brightness': 30, 'access_token': 'TOP_SECRET'}} for i in ids]
    return exposure, entries, [{'id': 'device', 'area_id': 'room'}], [{'area_id': 'room', 'name': 'Room'}], states


class Permissions(unittest.TestCase):
    def setUp(self):
        self.data = data()
        self.api = Mock()
        self.api.snapshot.side_effect = lambda: catalog(*self.data)
        self.api.intent.return_value = {'response_type': 'action_done', 'data': {'success': [], 'failed': []}}
        self.adapter = Adapter(self.api)
        self.adapter.begin({'device_id': 'device', 'satellite_id': 'satellite'})

    def test_catalog(self):
        text = self.adapter.call(READ, {})['result']
        self.assertIn('allowed', text)
        self.assertIn('Room', text)
        self.assertIn('brightness', text)
        self.assertNotIn('secret', text)
        self.assertNotIn('TOP_SECRET', text)
        names = {t['name'] for t in self.adapter.tools()}
        self.assertIn('script__allowed', names)
        self.assertNotIn('script__secret', names)
        self.assertEqual(len(catalog(*self.data)), 2)

    def test_native_intent_scope(self):
        self.adapter.call('intent__HassTurnOn', {'name': 'alias', 'domain': ['light'], 'area': 'Room'})
        self.api.intent.assert_called_once_with('HassTurnOn', {'name': 'alias', 'domain': ['light'], 'area': 'Room'}, {'device_id': 'device', 'satellite_id': 'satellite'})
        self.api.intent.reset_mock()
        self.data[0]['light.allowed']['conversation'] = False
        for name, args in [('intent__HassTurnOn', {'name': 'allowed', 'domain': ['light']}),
                           ('intent__HassTurnOn', {'name': 'secret'}), ('script__secret', {}),
                           ('call_service', {'service': 'homeassistant.restart'}),
                           ('intent__HassTurnOff', {}), ('intent__HassTurnOff', {'name': 'allowed', 'entity_id': 'light.secret'})]:
            with self.assertRaises(ValueError):
                self.adapter.call(name, args)
        self.api.intent.assert_not_called()

    def test_script_and_outside_turn(self):
        self.assertEqual(self.adapter.call('script__allowed', {}), {'result': {}})
        self.api.intent.assert_called_once_with('HassTurnOn', {'name': 'allowed', 'domain': ['script'], 'area': 'Room'}, {'device_id': 'device', 'satellite_id': 'satellite'})
        self.adapter.end()
        with self.assertRaises(ValueError):
            self.adapter.call('script__allowed', {})

    def test_error_no_details(self):
        self.api.intent.side_effect = RuntimeError('secret token')
        result = self.adapter.dispatch('tools/call', {'name': 'intent__HassTurnOn', 'arguments': {'name':'allowed','domain':['light']}})
        self.assertTrue(result['isError'])
        self.assertNotIn('secret token', str(result))

    def test_model_time_excludes_catalog_and_intent_even_when_ha_fails(self):
        with patch.object(diagnostics, 'time') as clock:
            clock.monotonic.return_value = 100.

            def snapshot():
                clock.monotonic.return_value += 3
                return catalog(*self.data)

            def intent(*args):
                clock.monotonic.return_value += 5
                raise TimeoutError()

            self.api.snapshot.side_effect = snapshot
            self.api.intent.side_effect = intent
            with diagnostics.model_phase('ответ LLM', api=self.api) as elapsed:
                clock.monotonic.return_value += .5
                result = self.adapter.dispatch('tools/call', {
                    'name': 'intent__HassTurnOn', 'arguments': {'name':'allowed','domain':['light']}})
                clock.monotonic.return_value += .25
            self.assertTrue(result['isError'])
            self.api.intent.assert_called_once()
            self.assertEqual(elapsed.seconds, .75)
            self.assertIsNone(self.api.model_timer)

    def test_overlapping_ha_waits_count_once_and_stop_on_timeout(self):
        with patch.object(diagnostics, 'time') as clock:
            clock.monotonic.return_value = 10.
            with self.assertRaises(TimeoutError), diagnostics.model_phase('подготовка KV', api=self.api) as elapsed:
                clock.monotonic.return_value = 11.
                with diagnostics.ha_wait(self.api):
                    clock.monotonic.return_value = 12.
                    with diagnostics.ha_wait(self.api):
                        clock.monotonic.return_value = 14.
                clock.monotonic.return_value = 15.
                raise TimeoutError()
            self.assertEqual(elapsed.seconds, 2.)
            self.assertIsNone(self.api.model_timer)

    def test_internal_http(self):
        server = LocalAdapter(self.api)
        try:
            request = {'jsonrpc': '2.0', 'id': 1, 'method': 'resources/read', 'params': {'uri': 'homeassistant://assist/context-snapshot'}}
            def post(token):
                return urllib.request.urlopen(urllib.request.Request(server.url, json.dumps(request).encode(), {'Authorization': 'Bearer '+token}), timeout=2)
            with self.assertRaises(urllib.error.HTTPError) as err:
                post('wrong')
            self.assertEqual(err.exception.code, 401)
            with diagnostics.model_phase('подготовка KV', api=self.api) as elapsed:
                with post(server.secret) as response:
                    self.assertIn('allowed', json.dumps(json.load(response)))
            self.assertGreater(elapsed.waited, 0)  # MCP's independent HTTP thread.
            self.assertEqual(server.server.server_address[0], '127.0.0.1')
        finally:
            server.close()

    @patch('ha_assist.http.client.HTTPConnection')
    def test_native_rest_and_port_guard(self, conn):
        raw = {'data': {'network': {'10200/tcp': None}, 'host_network': False}}
        mock = conn.return_value
        response = mock.getresponse.return_value
        response.status = 200
        response.read.side_effect = [json.dumps(raw).encode(), b'{"response_type":"action_done"}']
        result = AssistCore('secret').intent('HassTurnOn', {'name': 'allowed'}, {'device_id':'d'})
        self.assertEqual(result['response_type'], 'action_done')
        args = mock.request.call_args.args
        self.assertEqual(args[:2], ('POST', '/core/api/intent/handle'))
        self.assertEqual(json.loads(args[2]), {'name':'HassTurnOn','data':{'name':'allowed'},'language':'ru','assistant':'conversation','device_id':'d'})
        raw['data']['network']['10200/tcp'] = 10200
        response.read.side_effect = None
        response.read.return_value = json.dumps(raw).encode()
        with self.assertRaises(ValueError):
            check_private_port('secret')


class Standalone(unittest.TestCase):
    def config(self, **kw):
        return dict(ha_url='https://ha.example:8123', ha_token='test-token', **kw)

    @patch('ha_assist.check_private_port')
    @patch('ha_assist.AssistCore.snapshot')
    @patch('ha_assist.allowed_peer', return_value='192.168.10.2')
    def test_select_and_fail_closed(self, peer, snapshot, guard):
        with self.assertRaises(ConnectionNotConfigured):
            connection_settings({}, None)
        self.assertEqual(connection_settings({}, 'supervisor-test'), ({}, None))
        guard.assert_called_once_with('supervisor-test')
        env, source = connection_settings(self.config(), None)
        self.assertEqual(env, {'PULSAR_HA_URL': 'https://ha.example:8123', 'PULSAR_HA_TOKEN': 'test-token'})
        self.assertEqual(source, '192.168.10.2')
        snapshot.assert_called_once()
        snapshot.reset_mock()
        # Explicit settings take priority, but Supervisor keeps its port guard.
        self.assertEqual(connection_settings(self.config(), 'supervisor-test'), (env, None))
        self.assertEqual(peer.call_count, 1)
        self.assertEqual(guard.call_count, 2)
        for cfg in ({'ha_url': 'https://ha.example'}, {'ha_token': 'x'}, {'ha_allowed_ip': '192.168.10.2'},
                    {'ha_token': False, 'ha_url':'https://ha.example'}):
            with self.assertRaises(ValueError):
                connection_settings(cfg, 'supervisor-test')  # no fallback
        snapshot.side_effect = ValueError('auth or permissions refused')
        with self.assertRaises(ValueError):
            connection_settings(self.config(), None)
        guard.side_effect = ValueError('published port')
        with self.assertRaises(ValueError):
            connection_settings(self.config(), 'supervisor-test')

    @patch('ha_assist.default_gateways', return_value={'172.18.0.1'})
    @patch('ha_assist.socket.getaddrinfo')
    def test_pin_exact_address(self, resolve, gateways):
        def row(ip): return (socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 0))
        resolve.return_value = [row('192.168.10.2'), row('192.168.10.2')]
        self.assertEqual(allowed_peer('http://ha.example:8123'), '192.168.10.2')
        self.assertTrue(peer_allowed(('192.168.10.2', 49152), '192.168.10.2'))
        self.assertTrue(peer_allowed(('::ffff:192.168.10.2', 49152, 0, 0), '192.168.10.2'))
        self.assertFalse(peer_allowed(('192.168.10.3', 49152), '192.168.10.2'))
        self.assertFalse(peer_allowed(None, '192.168.10.2'))
        self.assertTrue(peer_allowed(None, None))  # Supervisor
        resolve.return_value = [row('192.168.10.2'), row('192.168.10.3')]
        with self.assertRaises(ValueError): allowed_peer('http://ha.example')
        self.assertEqual(allowed_peer('http://ha.example', '192.168.10.4'), '192.168.10.4')
        resolve.return_value = [row('172.18.0.1')]
        with self.assertRaises(ValueError): allowed_peer('http://ha.example')
        for bad in ('172.18.0.1', '0.0.0.0', '192.168.10.0/24', '224.0.0.1', '::1'):
            with self.assertRaises(ValueError): allowed_peer('http://ha.example', bad)

    def test_route_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            routes = Path(tmp, 'route')
            routes.write_text('Iface Destination Gateway Flags RefCnt Use Metric Mask\neth0 00000000 010012AC 0003 0 0 0 00000000\neth0 000012AC 00000000 0001 0 0 0 0000FFFF\n')
            self.assertEqual(default_gateways(routes), {'172.18.0.1'})

    def test_origin_validation(self):
        for url in ('file:///etc/passwd', 'https://name:pw@ha.example', 'https://ha.example/api',
                    'https://ha.example?abc=1', 'https://ha.example#foo', 'https://ha.example:bad',
                    'http://ha.example:0', 'https://ha.example\\@evil', ' https://ha.example'):
            with self.assertRaises(ValueError): endpoint(url)
        self.assertEqual(endpoint('http://192.168.10.2:8123/').hostname, '192.168.10.2')

    @patch('ha_assist.check_private_port')
    @patch('ha_assist.http.client.HTTPSConnection')
    def test_direct_rest_and_supervisor_guard(self, conn, guard):
        response = conn.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"response_type":"action_done"}'
        with patch.dict(os.environ, {'PULSAR_HA_URL':'https://ha.example:8123', 'PULSAR_HA_TOKEN':'test-token'}, clear=True):
            api = AssistCore()
            api.intent('HassTurnOn', {'name': 'allowed'}, {})
        conn.assert_called_once_with('ha.example', 8123, timeout=8)
        args = conn.return_value.request.call_args.args
        self.assertEqual(args[:2], ('POST', '/api/intent/handle'))
        self.assertEqual(args[3]['Authorization'], 'Bearer test-token')
        guard.assert_not_called()
        AssistCore('test-token', 'https://ha.example', 'supervisor-test').intent('HassTurnOn', {}, {})
        guard.assert_called_once_with('supervisor-test')
        response.status = 302
        with self.assertRaises(ValueError): api.intent('HassTurnOn', {}, {})
        self.assertEqual(conn.return_value.request.call_count, 3)

    def test_direct_websocket_permissions_and_no_redirect(self):
        fake = Mock()
        ws = fake.create_connection.return_value
        docs = data()
        ws.recv.side_effect = [json.dumps({'type':'auth_required'}), json.dumps({'type':'auth_ok'})] + [
            json.dumps({'type':'result', 'id':i, 'success':True, 'result':value}) for i,value in
            enumerate(({'exposed_entities':docs[0]}, *docs[1:]), 1)]
        with patch.dict(sys.modules, {'websocket': fake}):
            api = AssistCore('test-token', 'https://ha.example:8123')
            self.assertEqual(len(api.snapshot()), 2)
            fake.create_connection.assert_called_once_with('wss://ha.example:8123/api/websocket',
                timeout=5, suppress_origin=True, http_no_proxy=['ha.example'], redirect_limit=0)
            self.assertEqual(json.loads(ws.send.call_args_list[0].args[0]), {'type':'auth', 'access_token':'test-token'})
            ws.recv.side_effect = [json.dumps({'type':'auth_required'}), json.dumps({'type':'auth_invalid'})]
            with self.assertRaises(ValueError): api.snapshot()
            ws.recv.side_effect = [json.dumps({'type':'auth_required'}), json.dumps({'type':'auth_ok'}),
                                   json.dumps({'type':'result','id':1,'success':False})]
            with self.assertRaises(ValueError): api.snapshot()


class Rooms(unittest.TestCase):
    def test_device_satellite_override_and_unassigned(self):
        entities = [{'entity_id':'assist_satellite.sat', 'device_id':'dev', 'area_id':'bath'},
                    {'entity_id':'assist_satellite.inherited', 'device_id':'child'}]
        devices = [{'id':'dev', 'area_id':'kitchen'},
                   {'id':'child','via_device_id':'dev'},
                   {'id':'cycle','via_device_id':'cycle'}]
        areas = [{'area_id':'bath','name':'Ванная'}, {'area_id':'kitchen','name':'Кухня'}]
        self.assertEqual(source_room({'device_id':'dev'}, entities, devices, areas), 'Кухня')
        self.assertEqual(source_room({'device_id':'dev','satellite_id':'assist_satellite.sat'}, entities, devices, areas), 'Ванная')
        self.assertEqual(source_room({'satellite_id':'assist_satellite.inherited'}, entities, devices, areas), 'Кухня')
        self.assertEqual(source_room({'device_id':'cycle'}, entities, devices, areas), '')
        self.assertEqual(source_room({}, entities, devices, areas), '')
        self.assertEqual(source_room({'device_id':'unknown'}, entities, devices, areas), '')


if __name__ == '__main__':
    unittest.main()
