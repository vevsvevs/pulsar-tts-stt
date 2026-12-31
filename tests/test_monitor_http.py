"""Exercise the monitor/settings HTTP contract over a real local TCP socket."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import monitor
import model_store
import settings
from web_settings import SettingsControl


class SharedProcessMemory(unittest.TestCase):
    def snapshot(self, giga_pid, text_pid, *, shared=True, alisa_pid=1, consumers=()):
        tts, frontend = Mock(), Mock()
        tts.status.return_value = dict(name='tts', models=[
            dict(name='tts', model_family='Alisa', pid=alisa_pid),
            dict(name='tts', model_family='GigaEdge', pid=giga_pid)])
        frontend.profile = 'gigaedge' if shared else 'silero'
        frontend.status.return_value = dict(name='frontend', pid=text_pid, shared=shared, profile=frontend.profile,
                                            families=['Alisa', 'GigaEdge'] if shared else ['Alisa'],
                                            consumers=consumers)

        def tree(pid, index):
            size = 10 * (pid or 0)
            return dict(pss_bytes=size, rss_bytes=2 * size, pss_anon_bytes=size,
                        pss_file_bytes=0, pss_shmem_bytes=0, process_count=int(pid is not None))

        with patch.object(monitor.memory, 'tree', side_effect=tree), patch.object(monitor, 'weights_bytes', side_effect=[11, 21 if shared else 31, 10]):
            return monitor.snapshot(dict(tts=tts, frontend=frontend))

    def test_combined_sdk_counted_only_once(self):
        data = self.snapshot(2, 2)
        self.assertEqual(data['engines'], dict(pss_bytes=30, rss_bytes=60))
        self.assertEqual(data['model_engines'], data['engines'])
        tts, frontend = data['components'][:2]
        self.assertEqual(tts['models'][1]['pss_bytes'], 20)
        alisa, giga = tts['models']
        self.assertEqual(alisa['display'], dict(weights_bytes=21, frontend_accounted_in='GigaEdge'))
        self.assertEqual(giga['display'], dict(weights_bytes=31))
        self.assertEqual(tts['weights_bytes'] + frontend['weights_bytes'], 42)
        self.assertEqual(frontend['memory_accounted_in'], 'GigaEdge')
        self.assertEqual(frontend['process_count'], 0)
        self.assertIsNone(frontend['pss_bytes'])
        self.assertIsNone(frontend['rss_bytes'])

    def test_alisas_sdk_stays_counted_when_giga_voice_unloads(self):
        data = self.snapshot(None, 2)
        self.assertEqual(data['engines'], dict(pss_bytes=30, rss_bytes=60))
        self.assertEqual(data['model_engines'], dict(pss_bytes=10, rss_bytes=20))
        self.assertEqual(data['components'][1]['pss_bytes'], 20)
        alisa, giga = data['components'][0]['models']
        self.assertEqual(alisa['display']['pss_bytes'], 30)
        self.assertEqual(alisa['display']['rss_bytes'], 60)
        self.assertEqual(giga['pss_bytes'], 0)

    def test_idle_sdk_not_attributed_to_unloaded_alisa(self):
        for giga_pid in (None, 2):
            data = self.snapshot(giga_pid, 2, alisa_pid=None)
            self.assertEqual(data['engines'], dict(pss_bytes=20, rss_bytes=40))
            alisa = data['components'][0]['models'][0]
            self.assertNotIn('pss_bytes', alisa['display'])

    def test_text_process_visible_before_attach_and_after_detach(self):
        for shared, consumers, family in (
                (True, ['Alisa'], 'Alisa'), (True, ['GigaEdge'], 'GigaEdge'),
                (True, [], 'GigaEdge'), (False, [], 'Alisa')):
            with self.subTest(shared=shared, consumers=consumers):
                data = self.snapshot(None, 2, shared=shared, alisa_pid=None, consumers=consumers)
                self.assertEqual(data['model_engines'], dict(pss_bytes=0, rss_bytes=0))
                self.assertEqual(data['engines'], dict(pss_bytes=20, rss_bytes=40))
                for row in data['components'][0]['models']:
                    self.assertIsNone(row['pid'])
                    self.assertEqual(row['pss_bytes'], 0)
                    display = row.get('display', {})
                    if row['model_family'] == family:
                        self.assertTrue(display['frontend_only'])
                        self.assertEqual(display['pss_bytes'], 20)
                        self.assertEqual(display['rss_bytes'], 40)
                        self.assertEqual(display['pss_anon_bytes'], 20)
                        self.assertEqual(display['pss_file_bytes'], 0)
                    else:
                        self.assertNotIn('pss_bytes', display)

    def test_all_processes_gone_preserves_disk_sizes(self):
        data = self.snapshot(None, None, alisa_pid=None)
        self.assertEqual(data['engines'], dict(pss_bytes=0, rss_bytes=0))
        models = data['components'][0]['models']
        self.assertEqual([m['display'] for m in models],
                         [dict(weights_bytes=21), dict(weights_bytes=31)])
        self.assertTrue(all(m['rss_bytes'] == m['pss_bytes'] == 0 for m in models))

    def test_mitrokun_has_own_process(self):
        data = self.snapshot(2, 3, shared=False)
        self.assertEqual(data['engines'], dict(pss_bytes=60, rss_bytes=120))
        self.assertEqual(data['model_engines'], dict(pss_bytes=30, rss_bytes=60))
        self.assertEqual(data['components'][1]['pss_bytes'], 30)
        alisa, giga = data['components'][0]['models']
        self.assertEqual(alisa['display']['pss_bytes'], 40)
        self.assertEqual(alisa['display']['weights_bytes'], 21)
        self.assertEqual(giga['weights_bytes'], 31)
        self.assertEqual(giga['pss_bytes'], 20)
        self.assertEqual(giga['frontend_profile'], 'gigaedge')

    def test_external_text_processes_follow_their_active_voices(self):
        tts, first, second = Mock(), Mock(), Mock()
        alisa = dict(name='tts', model_family='Alisa', pid=1, state='idle')
        giga = dict(name='tts', model_family='GigaEdge', pid=2, state='idle')
        tts.status.return_value = dict(name='tts', models=[alisa, giga])
        first.profile, second.profile = 'ruaccent', 'silero'
        first.status.return_value = dict(pid=3, profile=first.profile, families=['Alisa'])
        second.status.return_value = dict(pid=4, profile=second.profile, families=['GigaEdge'])
        workers = dict(tts=tts, frontend=first, frontend_gigaedge=second)

        def tree(pid, index):
            return dict(pss_bytes=pid, rss_bytes=2*pid, process_count=1)

        def check(pss, weights):
            with patch.object(monitor.memory, 'tree', side_effect=tree), \
                    patch.object(monitor, 'weights_bytes', side_effect=[11, 21, 31, 41]):
                data = monitor.snapshot(workers)
            self.assertEqual(data['engines'], dict(pss_bytes=sum(pss), rss_bytes=2*sum(pss)))
            self.assertEqual(data['model_engines'], dict(pss_bytes=3, rss_bytes=6))
            models = data['components'][0]['models']
            self.assertEqual([m['display'].get('pss_bytes', m['pss_bytes']) for m in models], pss)
            self.assertEqual([m['display']['weights_bytes'] for m in models], weights)
            return models

        separate = check([4, 6], [42, 62])
        self.assertEqual([m['frontend_profile'] for m in separate], ['ruaccent', 'silero'])
        del workers['frontend_gigaedge']
        first.status.return_value.update(families=['Alisa', 'GigaEdge'])
        both = check([1, 5], [42, 52])
        self.assertEqual(both[0]['display']['frontend_accounted_in'], 'GigaEdge')
        giga['state'] = 'unloaded'  # Process retention keeps its PID but releases text to Alisa.
        self.assertNotIn('frontend_accounted_in', check([4, 2], [42, 52])[0]['display'])

    def test_shared_text_weights_listed_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'text').mkdir()
            (root / 'voice.onnx').write_bytes(b'123')
            (root / 'text' / 'text.onnx').write_bytes(b'45')
            (root / 'text' / 'text.onnx.data').write_bytes(b'6789')
            (root / 'text' / 'homographs.data').write_bytes(b'AB')
            tts = Mock()
            tts.frontend.profile = 'gigaedge'
            voice = dict(name='tts', model_family='GigaEdge')
            text = dict(name='frontend')

            def file_path(path):
                return root / path.removeprefix('/opt/gigaedge/tts/model').lstrip('/')

            with patch.object(monitor, 'Path', side_effect=file_path):
                self.assertEqual(monitor.weights_bytes(monitor._weight_source(tts, voice, separate_text=True)), 3)
                self.assertEqual(monitor.weights_bytes(monitor._weight_source(tts.frontend, text)), 8)
                self.assertEqual(monitor.weights_bytes(monitor._weight_source(tts, voice)), 11)

    def test_no_memory_alias_for_unloaded_models(self):
        row = self.snapshot(None, None)['components'][1]
        self.assertNotIn('memory_accounted_in', row)
        self.assertEqual(row['rss_bytes'], 0)


class SaveRuntime:
    def access(self, cfg):
        return {}, None

    async def switch(self, cfg, credentials):
        settings.save(cfg)


class AppLinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_card_for_each_installation_and_tab(self):
        for slug in ('de1d81ff_pulsar_tts_stt_dev', '12ab13cd_pulsar_tts_stt'):
            link = monitor.AppLink('private-token')
            info = {'data': {'slug': slug, 'options': {'ha_token': 'private-option'}}}
            with patch('ha_discovery.request', return_value=info) as get:
                for page in (monitor.HTML, monitor.SETTINGS_HTML):
                    body = await link.render(page.read_bytes())
                    self.assertIn(f'href="/config/app/{slug}/info" target="_top"'.encode(), body)
                    self.assertNotIn(b'private-', body)
                    self.assertNotIn(b'data-ha-back hidden', body)
                get.assert_called_once_with('private-token', 'GET', '/addons/self/info')

    async def test_no_broken_link_on_standalone_or_unavailable_supervisor(self):
        page = monitor.HTML.read_bytes()
        reply = {'data': {'slug': 'local_pulsar_tts_stt'}}
        link = monitor.AppLink('secret')
        with patch('ha_discovery.request', side_effect=[
                OSError(), {}, {'data': {'slug': '../bad"'}}, reply]) as get:
            self.assertEqual(await monitor.AppLink(None).render(page), page)
            get.assert_not_called()
            for _ in range(3):
                self.assertEqual(await link.render(page), page)
            self.assertIn(b'/config/app/local_pulsar_tts_stt/info', await link.render(page))


class MonitorHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.limit = self.enterContext(patch.object(settings, 'thread_limit', return_value=4))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.config = root / 'settings.json'
        config_patch = patch.object(settings, 'CONFIG', self.config)
        config_patch.start()
        self.addCleanup(config_patch.stop)
        for module, name, path in [(model_store, 'DATA', root),
                                   (model_store.gigaam, 'CACHE', root / 'gigaam'),
                                   (model_store.edge, 'CACHE', root / 'gigaedge'),
                                   (model_store.ru, 'CACHE', root / 'ruaccent')]:
            self.enterContext(patch.object(module, name, path))
        value = dict(settings.DEFAULTS, ha_url='http://ha.local:8123', ha_token='private-test-token')
        self.control = SettingsControl(value, False, SaveRuntime(), token_path=root / 'admin')
        self.server = await monitor.serve({}, '127.0.0.1', 0, control=self.control)
        self.addAsyncCleanup(self.close_server)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close_server(self):
        self.server.close()
        await self.server.wait_closed()

    async def request(self, path, method='GET', *, headers=None, body=None):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
        try:
            fields = {'Host': 'localhost', **(headers or {})}
            payload = b'' if body is None else json.dumps(body).encode()
            if body is not None:
                fields['Content-Length'] = str(len(payload))
            request = f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in fields.items())
            writer.write((request + '\r\n').encode() + payload)
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), 5)
        finally:
            writer.close()
            await writer.wait_closed()
        header, payload = response.split(b'\r\n\r\n', 1)
        return header, payload

    def credentials(self, csrf=None):
        return {'Authorization': 'Bearer ' + self.control.admin,
                'Content-Type': 'application/json', 'X-Pulsar-CSRF': csrf or self.control.csrf}

    async def test_known_paths_and_http_methods(self):
        pages = {'/': monitor.HTML, '/monitor': monitor.HTML, '/settings': monitor.SETTINGS_HTML}
        for path in (*pages, '/api/status'):
            with self.subTest(path=path):
                headers, payload = await self.request(path)
                self.assertIn(b'200 OK', headers)
                self.assertTrue(payload)
                if path in pages:
                    self.assertIn(b'text/html; charset=utf-8', headers)
                    self.assertEqual(payload, pages[path].read_bytes())
                headers, _ = await self.request(path, 'POST')
                self.assertIn(b'405 Method Not Allowed', headers)
                self.assertIn(b'Allow: GET\r\n', headers + b'\r\n')
        headers, _ = await self.request('/does-not-exist', 'POST')
        self.assertIn(b'404 Not Found', headers)
        headers, _ = await self.request('/api/settings', 'PUT', headers=self.credentials())
        self.assertIn(b'405 Method Not Allowed', headers)
        self.assertIn(b'Allow: GET, POST', headers)

    async def test_read_only_monitor_preserves_status_contract(self):
        # The older gateway tests use serve() without a settings controller.
        await self.close_server()
        self.server = await monitor.serve({}, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]
        headers, page = await self.request('/', 'GET')
        self.assertIn(b'200 OK', headers)
        self.assertEqual(page, monitor.HTML.read_bytes())
        headers, _ = await self.request('/settings')
        self.assertIn(b'404 Not Found', headers)
        headers, _ = await self.request('/api/status', 'POST')
        self.assertIn(b'405 Method Not Allowed', headers)
        headers, _ = await self.request('/api/settings', 'GET')
        self.assertIn(b'404 Not Found', headers)

    async def test_clear_token_without_exposing_or_clearing_address(self):
        path = '/api/settings'
        headers, data = await self.request(path, 'POST', headers=self.credentials(), body={'settings': {'ha_token': ''}})
        self.assertIn(b'202 Accepted', headers)
        self.assertEqual(json.loads(data)['state'], 'checking')
        await asyncio.wait_for(self.control.task, 2)
        self.assertEqual(self.control.result['state'], 'done', self.control.result)
        config = settings.load()
        self.assertEqual(config['ha_token'], '')
        self.assertEqual(config['ha_url'], 'http://ha.local:8123')
        self.assertFalse(settings.public(config)['ha_token_set'])

    async def test_thread_limit_is_fresh_and_checked_on_submit(self):
        path = '/api/settings'
        for n in (4, 1, 2):
            self.limit.return_value = n
            headers, data = await self.request(path, headers=self.credentials())
            self.assertIn(b'200 OK', headers)
            view = json.loads(data)
            self.assertEqual(view['choices']['threads'], list(range(1, n + 1)))
            self.assertNotIn('frontend_threads', view['settings'])
            for key in settings.THREAD_FIELDS:
                self.assertLessEqual(view['settings'][key], n)
                headers, _ = await self.request(path, 'POST', headers=self.credentials(),
                                                body={'settings': {key: n + 1}})
                self.assertIn(b'400 Bad Request', headers)
        self.assertFalse(self.config.exists())

    async def test_settings_auth_live_save(self):
        path = '/api/settings'
        headers, _ = await self.request(path)
        self.assertIn(b'401 Unauthorized', headers)
        headers, data = await self.request(path, headers=self.credentials())
        self.assertIn(b'200 OK', headers)
        view = json.loads(data)
        self.assertNotIn(b'private-test-token', data)
        self.assertTrue(view['settings']['ha_token_set'])
        self.assertEqual(view['csrf'], self.control.csrf)
        change = {'settings': {'threads': 3}}
        headers, _ = await self.request(path, 'POST', headers=self.credentials('incorrect'), body=change)
        self.assertIn(b'403 Forbidden', headers)
        self.assertFalse(self.config.exists())
        headers, _ = await self.request(path, 'POST', headers=self.credentials(), body={'settings': {'threads': 0}})
        self.assertIn(b'400 Bad Request', headers)
        headers, data = await self.request(path, 'POST', headers=self.credentials(), body={'settings': {'tts': True}})
        self.assertIn(b'200 OK', headers)
        self.assertEqual(json.loads(data), {'state': 'unchanged'})
        headers, data = await self.request(path, 'POST', headers=self.credentials(), body=change)
        self.assertIn(b'202 Accepted', headers)
        self.assertEqual(json.loads(data)['state'], 'checking')
        await asyncio.wait_for(self.control.task, 2)
        self.assertEqual(self.control.result['state'], 'done', self.control.result)
        self.assertEqual(settings.load()['threads'], 3)
        self.assertNotIn('frontend_threads', settings.read(self.config))
        self.assertEqual(settings.load()['ha_token'], 'private-test-token')


    async def submit(self, body):
        header, data = await self.request('/api/settings', 'POST', headers=self.credentials(), body=body)
        self.assertIn(b'202 Accepted', header)
        await asyncio.wait_for(self.control.task, 3)
        _, progress = await self.request('/api/settings/progress', headers=self.credentials())
        self.assertNotIn(b'private-test-token', progress)
        result = json.loads(progress)
        self.assertEqual(json.loads(data)['id'], result['id'])
        return result

    async def test_area_list_auth_and_binding_to_address(self):
        path = '/api/settings/areas'
        for headers, status in [({}, b'401'), (self.credentials('stale'), b'403'),
                                ({**self.credentials(), 'Sec-Fetch-Site':'cross-site'}, b'403')]:
            header, _ = await self.request(path, 'POST', headers=headers, body={})
            self.assertIn(status, header)
        with patch.object(self.control.runtime, 'area_choices', create=True,
                          return_value={'stable':'Кухня'}) as areas:
            header, _ = await self.request(path,'POST',headers=self.credentials(),
                                           body={'ha_url':'http://other.local'})
            self.assertIn(b'400',header)
            areas.assert_not_called()
            header, data = await self.request(path,'POST',headers=self.credentials(),body={})
            self.assertIn(b'200',header)
            self.assertEqual(json.loads(data)['areas'], {'stable':'Кухня'})
            self.assertNotIn(b'private-test-token',data)
            self.assertEqual(areas.call_args.args[0]['ha_token'],'private-test-token')
            self.assertFalse(self.config.exists())

    async def test_area_required_and_rechecked_after_review(self):
        body={'settings':{'conversation':True}}
        for value in ['', None, 2, '  ']:
            body['settings']['conversation_area_id']=value
            header,_=await self.request('/api/settings','POST',headers=self.credentials(),body=body)
            self.assertIn(b'400',header)
        body['settings']['conversation_area_id']='stable'
        with patch.object(self.control.runtime,'area_choices',create=True,return_value={}) as areas, \
                patch.object(model_store,'plan',return_value=([],[dict(field='stt',name='STT')],{})) as plan:
            result=await self.submit(body)
            self.assertEqual(result['state'],'error')
            plan.assert_not_called()
            areas.return_value={'stable':'Кухня'}
            result=await self.submit(body)
            self.assertEqual(result['state'],'review')
            areas.return_value={'another':'Кухня'}
            result=await self.submit({'confirm':result['id']})
            self.assertEqual(result['state'],'error')
            self.assertFalse(self.config.exists())
            areas.return_value={'stable':'Столовая'}
            plan.return_value=([],[],{})
            self.assertEqual((await self.submit(body))['state'],'done')
            self.assertEqual(settings.load()['conversation_area_id'],'stable')
            self.assertNotIn('Столовая',self.config.read_text())
            areas.return_value={}
            self.assertEqual((await self.submit(body))['state'],'error')

    async def test_unavailable_or_interrupted_stt_keeps_bundled_conversation(self):
        with patch.object(model_store, 'probe', side_effect=OSError()) as probe, \
                patch.object(self.control.runtime, 'area_choices', create=True, return_value={'stable':'Кухня'}), \
                patch.object(model_store.gigaam, 'prepare', side_effect=OSError()) as download:
            change = dict(stt=True, stt_model='GigaAM v4 CTC', conversation=True,
                          conversation_area_id='stable', threads=3)
            result = await self.submit({'settings':change})
            self.assertEqual(result['state'], 'review', result)
            self.assertNotIn('source', result['warnings'][0])
            self.assertFalse(result['restored']['stt'])
            self.assertEqual(result['restored']['stt_model'], settings.DEFAULTS['stt_model'])
            self.assertEqual(result['downloads'], [])
            self.assertNotIn('conversation', result['restored'])
            probe.side_effect = lambda url, size: size
            result = await self.submit({'settings':change})
            self.assertEqual([x['name'] for x in result['downloads']], ['GigaAM v4 CTC'])
            self.assertEqual(set(result['downloads'][0]), {'name', 'size'})
            self.assertGreater(result['downloads'][0]['size'], 0)
            download.assert_not_called()
            self.assertFalse(self.config.exists())
            result = await self.submit({'confirm':result['id']})
            self.assertTrue(result['warnings'][0]['interrupted'])
            self.assertNotIn('source', result['warnings'][0])
            self.assertFalse(result['restored']['stt'])
            self.assertNotIn('conversation', result['restored'])
            self.assertEqual(result['downloads'], [])
            self.assertFalse(self.config.exists())
            result = await self.submit({'confirm':result['id']})
            self.assertEqual(result['state'], 'done')
            self.assertEqual(settings.load()['threads'], 3)
            self.assertFalse(settings.load()['stt'])
            self.assertTrue(settings.load()['conversation'])

    async def test_deduplicate_and_one_time_confirmation(self):
        _, data = await self.request('/api/settings/progress')
        self.assertNotIn(b'private-test-token', data)
        with patch.object(model_store, 'probe', side_effect=lambda url, size: size):
            change = dict(stt=True, stt_model='GigaAM v4 CTC', frontend_profile='ruaccent')
            result = await self.submit({'settings':change})
            self.assertEqual(result['state'], 'review', result)
            groups = list(model_store.groups(dict(settings.DEFAULTS, **change)))
            self.assertEqual(len(groups), 1)
            self.assertEqual(result['downloads'], model_store.describe(groups * 2))
            self.assertEqual(result['downloads'][0]['name'], 'GigaAM v4 CTC')
            self.assertFalse(self.config.exists())
            with patch.object(model_store.gigaam, 'prepare') as download:
                self.assertEqual((await self.submit({'confirm':result['id']}))['state'], 'done')
                download.assert_called_once()
            header, _ = await self.request('/api/settings','POST',headers=self.credentials(),body={'confirm':result['id']})
            self.assertIn(b'400 Bad Request', header)

    async def test_all_voices_and_profiles_are_local(self):
        from itertools import product
        with patch.object(model_store, 'probe') as probe:
            for voice in (*settings.VOICES[1:], settings.VOICES[0]):
                for alisa, giga in product(settings.FRONTEND_PROFILES, repeat=2):
                    change = dict(tts_model=voice, frontend_profile=alisa, gigaedge_frontend_profile=giga)
                    result = await self.submit({'settings': change})
                    self.assertEqual(result['state'], 'done', result)
                    _, data = await self.request('/api/settings', headers=self.credentials())
                    view = json.loads(data)
                    self.assertEqual(view['choices']['frontend_profiles'], settings.FRONTEND_CHOICES)
                    saved = view['settings']
                    self.assertEqual({k: saved[k] for k in change}, change)
                    self.assertTrue({'frontend_normalizer','frontend_accent','frontend_foreign'}.isdisjoint(saved))
            probe.assert_not_called()

    async def test_reject_retired_profile_options(self):
        for change in (dict(frontend_normalizer='pulsar'), dict(frontend_accent='gigaedge'),
                       dict(frontend_foreign='gigaedge'), dict(frontend_profile='pulsar'),
                       dict(frontend_threads=2), dict(threads=3, frontend_threads=2),
                       dict(frontend_profile='auto'), dict(gigaedge_frontend_profile='auto'),
                       dict(gigaedge_frontend_profile='pulsar'), dict(frontend_unload_with_tts=True)):
            header, _ = await self.request('/api/settings', 'POST', headers=self.credentials(), body={'settings':change})
            self.assertIn(b'400 Bad Request', header)
        self.assertFalse(self.config.exists())

    async def test_disk_shortage_does_not_change_config(self):
        with patch.object(model_store, 'probe', side_effect=lambda url, size: size), patch('shutil.disk_usage') as usage:
            usage.return_value.free = 1
            result = await self.submit({'settings':dict(stt=True, stt_model='GigaAM v4 CTC')})
            self.assertEqual(result['state'], 'error')
            self.assertIn('места', result['message'])
            self.assertFalse(self.config.exists())


if __name__ == '__main__':
    unittest.main()
