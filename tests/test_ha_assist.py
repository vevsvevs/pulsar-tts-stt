"""No HA installation, token or model required; exercise the permission boundary."""
import json
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

from ha_assist import Adapter, AssistCore, LocalAdapter, READ, catalog, context_text, check_private_port, source_room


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

    def test_internal_http(self):
        server = LocalAdapter(self.api)
        try:
            request = {'jsonrpc': '2.0', 'id': 1, 'method': 'resources/read', 'params': {'uri': 'homeassistant://assist/context-snapshot'}}
            def post(token):
                return urllib.request.urlopen(urllib.request.Request(server.url, json.dumps(request).encode(), {'Authorization': 'Bearer '+token}), timeout=2)
            with self.assertRaises(urllib.error.HTTPError) as err:
                post('wrong')
            self.assertEqual(err.exception.code, 401)
            with post(server.secret) as response:
                self.assertIn('allowed', json.dumps(json.load(response)))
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
