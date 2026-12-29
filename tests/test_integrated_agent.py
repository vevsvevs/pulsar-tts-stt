"""Configuration, disk cache, HA state deltas and prefill lifecycle."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

import diagnostics
import gigaam
import settings
from assist_session import AssistSession
from conversation_worker import ConversationWorker
from conversation import Reply


class Parameters(unittest.TestCase):
    def test_role_defaults_and_override(self):
        for legacy in (False, True):
            cfg = settings.validate({}, legacy=legacy)
            self.assertEqual(settings.agent_persona(cfg), ('female', 'formal'))
            self.assertFalse(cfg['stt_prepack'])
            self.assertNotIn('conversation_room_cache', cfg)
        for voice in settings.VOICES:
            cfg = settings.validate(dict(tts_model=voice))
            self.assertEqual(settings.agent_persona(cfg)[0], 'male' if voice.endswith('мужской') else 'female')
            self.assertEqual(settings.agent_persona(dict(cfg, tts=False))[0], 'female')
            for gender in ['male','female']:
                for pronoun in ['formal','informal']:
                    cfg.update(conversation_gender=gender, conversation_pronoun=pronoun)
                    self.assertEqual(settings.agent_persona(settings.validate(cfg)), (gender, pronoun))
        for bad in [dict(stt_prepack=1), dict(conversation_room_cache=1), dict(conversation_gender='x'),
                    dict(conversation_pronoun='auto'),dict(conversation_prompt='test')]:
            with self.assertRaises(settings.SettingsError):
                settings.validate(bad)

    def test_prepack_changes_only_session_option(self):
        for enabled in (False, True):
            opts = Mock(_lite=False)
            with patch.dict(sys.modules, onnx_asr=Mock(), onnxruntime=Mock(SessionOptions=lambda:opts)):
                gigaam.load('v4_rnnt', '.', 2, prepack=enabled)
            entries = dict(x.args for x in opts.add_session_config_entry.call_args_list)
            self.assertEqual(entries.get('session.disable_prepacking'), None if enabled else '1')
            self.assertEqual(entries['session.intra_op.allow_spinning'], '0')
            self.assertFalse(opts.enable_mem_pattern or opts.enable_cpu_mem_arena)
            self.assertEqual(opts.intra_op_num_threads, 2)

    def test_retired_cache_option(self):
        for enabled in (False, True):
            with tempfile.TemporaryDirectory() as root, patch.object(settings, 'CONFIG', Path(root)/'profile'):
                settings.CONFIG.write_text(json.dumps(dict(conversation_room_cache=enabled,
                                                           conversation_area_id='kitchen')))
                cfg = settings.load()
                self.assertNotIn('conversation_room_cache', cfg)
                self.assertEqual(cfg['conversation_area_id'], 'kitchen')

    def test_registry_event_during_list(self):
        session = AssistSession('test', 'http://127.0.0.1', None)
        session.ws, session.registry_ids = Mock(), {1: 'area'}

        def send(command):
            if command == 'homeassistant/expose_entity/list':
                return {'exposed_entities': {}}
            if command == 'config/area_registry/list':
                if not session.revision['area']:
                    session._event(dict(id=1, event={}))
                    return ['stale']
                return [dict(area_id='a', name='fresh')]
            return []

        session._send = send
        session._sync()
        self.assertEqual(session.areas, {'a':'fresh'})
        self.assertEqual(session.registry_reads, 4)

    def test_area_plan_source_priority_and_removal(self):
        lost = Mock()
        api = AssistSession('test', 'http://127.0.0.1', None, default_area='hall', on_removed=lost)
        areas = [dict(area_id=k, name=v) for k,v in [('hall','Холл'),('bed','Спальня'),('other','Гараж')]]
        devices = [dict(id='speaker',area_id='bed')]
        entities = [dict(entity_id='assist_satellite.one',device_id='speaker'),
                    dict(entity_id='assist_satellite.two',area_id='bed'),
                    dict(entity_id='assist_satellite.disabled',area_id='other',disabled_by='user'),
                    dict(entity_id='assist_satellite.unknown')]
        api._query = lambda f: f({},entities,devices,areas)
        api._publish_areas(areas)
        self.assertEqual(api.rooms(), ['Спальня','Холл'])
        self.assertEqual(api.snapshot_for({})[0], 'Холл')
        self.assertEqual(api.snapshot_for({'satellite_id':'assist_satellite.one'})[0], 'Спальня')
        self.assertEqual(api.snapshot_for({'device_id':'speaker'})[0], 'Спальня')
        self.assertEqual(api.snapshot_for({'satellite_id':'assist_satellite.unknown'})[0], 'Холл')
        api._drop()
        self.assertEqual(api.default_area, 'hall')
        areas[0]['name']='Прихожая'
        api._publish_areas(areas)
        self.assertEqual(api.snapshot_for({})[0], 'Прихожая')
        lost.assert_not_called()
        api.registry_ids={1:'area'}
        api._event(dict(id=1,event={'data':{'area_id':'hall','action':'remove'}}))
        api._publish_areas(areas)  # recreated with the same slug
        self.assertEqual(api.snapshot_for({})[0], '')
        lost.assert_called_once_with('hall')
        api.default_area='bed'
        self.assertEqual(api.rooms(), ['Спальня'])
        api._publish_areas(areas[:1])
        self.assertFalse(api.default_area)

    def test_state_delta_and_registry_isolation(self):
        a = AssistSession('test', 'http://127.0.0.1', None)
        a.state_id, a.registry_ids = 5, {1:'area'}
        a.registries = {'area':[], 'entity':[]}
        def event(data):
            a._event(dict(id=5,event=data))
        event({'a':{'light.one': {'s':'on','a':{'brightness':200,'friendly_name':'A'}}}})
        event({'c':{'light.one': {'+':{'s':'off'}, '-':{'a':['brightness']}}}})
        self.assertEqual(a.states['light.one']['state'], 'off')
        self.assertEqual(a.states['light.one']['attributes'], {'friendly_name':'A'})
        a._event(dict(id=1,event={}))
        self.assertEqual(a.registries, {'entity':[]})
        event({'r':['light.one']})
        self.assertEqual(a.states, {})


class PipelineLookup(unittest.TestCase):
    def setUp(self):
        self.api = AssistSession('test', 'http://127.0.0.1', None)
        self.api.ws = Mock()
        self.api.ws.gettimeout.return_value = 5
        self.api.serial = 0
        self.agent = 'conversation.renamed'
        self.api.registries = {'entity':[dict(entity_id=self.agent, platform='wyoming')]}
        self.ctx = dict(conversation_id='same', satellite_id='assist_satellite.a', device_id='d')
        self.pipes = {key:dict(id=key, conversation_engine=self.agent, tts_engine='tts.lab',
                               tts_voice='ru_RU-gigaedge-'+role)
                      for key, role in [('a','male'), ('b','female')]}
        self.runs = {}
        self.api.recv = self.reply

    def trace(self, pid, **overrides):
        ctx = {**self.ctx, **overrides}
        return [dict(type='run-start',data=dict(pipeline=pid,conversation_id=ctx['conversation_id'])),
                dict(type='intent-start',data=dict(engine=self.agent,**ctx))]

    def reply(self):
        req = json.loads(self.api.ws.send.call_args.args[0])
        pid = req.get('pipeline_id')
        if not pid:
            data = dict(pipelines=list(self.pipes.values()))
        elif 'pipeline_run_id' not in req:
            data = dict(pipeline_runs=[dict(timestamp=i, pipeline_run_id=k)
                                       for i,(k,(p,_)) in enumerate(self.runs.items()) if p == pid])
        else:
            data = dict(events=self.runs[req['pipeline_run_id']][1])
        return dict(id=req['id'],type='result',success=True,result=data)

    def test_switch_same_dialog_and_source(self):
        self.runs['r1'] = 'a', self.trace('a')
        self.runs['r2'] = 'b', self.trace('b', satellite_id='assist_satellite.b')
        self.runs['r3'] = 'b', self.trace('b', device_id='other')
        self.runs['r4'] = 'b', self.trace('b', conversation_id='other')
        self.assertEqual(self.api.resolve_gender(self.ctx), 'male')
        self.runs['r5'] = 'b', self.trace('b')
        self.assertIsNone(self.api.resolve_gender(self.ctx))  # ambiguous
        self.runs['r1'][1].append(dict(type='intent-end'))
        self.assertEqual(self.api.resolve_gender(self.ctx), 'female')
        self.pipes['b']['tts_voice'] = 'ru_RU-gigaedge-male'
        self.assertEqual(self.api.resolve_gender(self.ctx), 'male')
        self.pipes['b']['tts_voice'] = 'ru_RU-alisa-medium'
        self.assertEqual(self.api.resolve_gender(self.ctx), 'female')
        for voice in [None, 'external', 'unknown-male']:
            self.pipes['b']['tts_voice'] = voice
            self.assertIsNone(self.api.resolve_gender(self.ctx))
        self.assertEqual(self.api.finished, {('a','r1')})
        self.api.ws.settimeout.assert_called_with(5)

    def test_closed_missing_and_invalid_traces(self):
        self.assertIsNone(self.api.resolve_gender({}))
        self.api.ws.send.assert_not_called()
        for event in ('error','intent-end','run-end'):
            self.runs[event] = 'a', self.trace('a')+[dict(type=event)]
        self.runs['missing'] = 'b', self.trace('b')[:1]
        self.runs['wrong'] = 'a', self.trace('b')
        self.assertIsNone(self.api.resolve_gender(self.ctx))
        self.assertEqual(len(self.api.finished), 3)

    def test_bounded_and_denied(self):
        for i in range(100):
            self.runs[str(i)] = 'a', self.trace('a',conversation_id=str(i))
        self.assertIsNone(self.api.resolve_gender(self.ctx))
        self.assertEqual(self.api.serial, 1 + 2 + 12)
        self.api.recv = lambda: dict(id=self.api.serial,type='result',success=False)
        self.assertIsNone(self.api.resolve_gender(self.ctx))
        self.assertIsNotNone(self.api.ws)
        self.api.recv = Mock(side_effect=TimeoutError)
        self.assertIsNone(self.api.resolve_gender(self.ctx))
        self.assertIsNone(self.api.ws)
        self.assertFalse(self.api.registries)


class Idle(unittest.IsolatedAsyncioTestCase):
    async def create(self, idle, *, root=None, rooms=('',), **options):
        if root is None:
            folder = tempfile.TemporaryDirectory()
            self.addCleanup(folder.cleanup)
            root = Path(folder.name)
        with patch('gigaedge_models.CACHE', root):
            worker = ConversationWorker(root, idle, root/'opt'/'function_calling', 2, ('female','formal'), 'private', {}, **options)
        self.assertEqual(worker.scenes.root, root / 'scenes')
        worker.scenes.engine = 'test-engine'
        self.addAsyncCleanup(worker.close)
        worker.api = Mock(area_names=frozenset(rooms), default_room=rooms[-1], default_area='', areas={},
                          warm_rooms=rooms)
        worker.api.snapshot.return_value = [dict(id='x',name='x',area='',aliases=[],area_aliases=[],attributes={})]
        worker.api.snapshot_for.return_value = (rooms[-1], worker.api.snapshot.return_value)
        worker.backend = Mock(open=AsyncMock(), close=AsyncMock(), warm=AsyncMock(side_effect=self.transfer),
                              context=None, follow=False, last=0, ask=AsyncMock(return_value=Reply('ok',True)))
        worker.backend.bridge.process = Mock(pid=42,returncode=None)
        return worker

    @staticmethod
    async def transfer(room, gender, fd):
        if fd is None:
            return 3
        assert os.fstat(fd).st_nlink == 0 and not os.get_inheritable(fd)
        payload = (room + gender).encode() * 20
        if os.pread(fd, 1000, 0) == payload:
            return 1
        os.ftruncate(fd, 0)
        os.pwrite(fd, payload, 0)
        return 2

    async def test_voice_prefetch_reuses_auto_lookup_and_respects_fixed_gender(self):
        ctx = {'conversation_id': 'same', 'device_id': 'one', 'satellite_id': 's', 'extra': 'private'}
        for auto in (False, True):
            worker = await self.create(0, auto_gender=auto, rooms=('A',))
            worker.hint_voice = Mock()
            worker.api.resolve_voice.return_value = ('male', 'ru_RU-gigaedge-male')
            worker.start()
            await worker.preload
            await worker.ask('test', ctx)
            worker.api.resolve_gender.assert_not_called()
            if auto:
                worker.hint_voice.assert_called_once_with('ru_RU-gigaedge-male')
                worker.api.resolve_voice.assert_called_once_with(ctx)
                self.assertEqual(worker.gender, 'male')
            else:
                worker.hint_voice.assert_called_once_with(intent={k:v for k,v in ctx.items() if k != 'extra'})
                worker.api.resolve_voice.assert_not_called()
                self.assertEqual(worker.gender, 'female')

    async def test_one_active_across_rooms_and_genders(self):
        for auto, count in [(False,6),(True,12)]:
            worker = await self.create(0, auto_gender=auto, rooms=tuple('BCDEFA'))
            worker.start()
            await worker.preload
            self.assertEqual((worker.saves,worker.room,worker.gender), (count,'A','female'))
            self.assertEqual(len(worker.scenes.sizes), count)
            for room, role in [('B','male'), ('B','female'), ('A','male'), ('D',None)]:
                worker.api.snapshot_for.return_value = (room, worker.api.snapshot.return_value)
                worker.api.resolve_gender.return_value = role
                await worker.ask('test', {'conversation_id':'shared'})
                expected = role if auto and role else 'female'
                self.assertEqual((worker.room, worker.gender), (room, expected))
                self.assertEqual(worker.backend.warm.call_args.args[:2], (room, expected))
                self.assertEqual(worker.status()['active_room'], room)
                with self.assertRaises(OSError):
                    os.fstat(worker.backend.warm.call_args.args[2])
            self.assertEqual(worker.voice_fallbacks, int(auto))
            self.assertEqual(worker.api.resolve_gender.call_count, 4 if auto else 0)
            self.assertEqual(worker.saves, count)
            self.assertEqual(worker.hits, 4 if auto else 3)
            worker.backend.open.assert_awaited_once()

    async def test_reopen_only_selected_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for index, idle in enumerate((1, 1, 0)):
                w = await self.create(idle, root=root, auto_gender=True, rooms=('B','A'))
                w.start()
                await w.preload
                self.assertEqual(w.status()['scene_count'], 4)
                if index == 0:
                    self.assertEqual(w.saves, 4)
                    times = {p:p.stat().st_mtime_ns for p in w.scenes.root.iterdir()}
                    self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in times))
                    self.assertTrue(all(len(p.stem)==64 for p in times))
                else:
                    self.assertEqual(w.backend.open.await_count, int(not idle))
                    self.assertEqual(w.hits, int(not idle))
                    w.api.resolve_gender.return_value = 'male'
                    await w.ask('test', {})
                    self.assertEqual(w.hits, 1 + int(not idle))
                    self.assertEqual(w.saves, 0)
                    self.assertEqual(times, {p:p.stat().st_mtime_ns for p in w.scenes.root.iterdir()})
                await w.close()
            w = await self.create(1, root=root, rooms=('A',))
            w.scenes.engine = 'different-sdk'
            w.start()
            await w.preload
            self.assertEqual((w.saves, w.hits), (1, 0))
            self.assertEqual(len(list(w.scenes.root.iterdir())), 1)
            self.assertFalse(any(p.exists() for p in times))

    async def test_unsafe_files_and_failed_publication(self):
        w = await self.create(1, rooms=('A',))
        w.start()
        await w.preload
        original = w.scenes.path(('A','female'))
        other = original.parent.parent/'outside'
        other.write_bytes(b'private' * 40)
        original.unlink()
        original.symlink_to(other)
        await w.ask('test', {})
        self.assertEqual((w.hits, w.saves), (0, 2))
        self.assertFalse(original.is_symlink())
        self.assertEqual(other.read_bytes(), b'private' * 40)
        await w.unload()
        original.write_bytes(b'bad')
        with patch('scene_store.os.replace', side_effect=OSError('full')):
            await w.ask('test', {})
            await w.preload
        self.assertEqual(original.read_bytes(), b'bad')
        self.assertEqual(list(original.parent.iterdir()), [original])
        self.assertEqual(w.status()['warmup']['state'], 'error')
        self.assertEqual(w.failures, 0)

    async def test_progress_complete_partial_error(self):
        for outcome, state, done in [(2,'complete',2),(3,'partial',1),(0,'partial',1),
                                      (TimeoutError(),'partial',1)]:
            w = await self.create(10, auto_gender=True)
            async def fail_second(room, gender, fd):
                if gender == 'female' and outcome != 2:
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome
                return await self.transfer(room, gender, fd)
            w.backend.warm.side_effect = fail_second
            w.start()
            await w.preload
            report = w.status()['warmup']
            self.assertEqual((report['state'],report['done'],report['total']), (state,done,2))
            self.assertEqual(report['seconds'] is not None, state == 'complete')
            self.assertIsNone(w.pid)

    async def test_initial_time_only_includes_successful_kv_work(self):
        w = await self.create(60)
        clock = Mock()
        clock.monotonic.return_value = 100.

        def advance(seconds):
            clock.monotonic.return_value += seconds

        def snapshot():
            if w.api.snapshot.call_count == 1:
                advance(50)
                w.backend.context = ('live',)
                w.backend.last = clock.monotonic()
            return w.api.snapshot.return_value

        async def sleep(delay):
            advance(delay)
            await asyncio.sleep(0)

        index = w.scenes.index

        async def scan(*args):
            advance(.25)
            await index(*args)

        def load():
            advance(4)
            with diagnostics.ha_wait(w.api):
                advance(8)

        async def transfer(*args):
            advance(1.5)
            with diagnostics.ha_wait(w.api):
                advance(5)
            return await self.transfer(*args)

        w.api.snapshot.side_effect = snapshot
        w.scenes.index = scan
        w.backend.open.side_effect = load
        w.backend.close.side_effect = lambda: advance(3)
        w.backend.warm.side_effect = transfer
        # Keep the event loop on its own real clock.
        with (patch('conversation_worker.time', clock), patch('diagnostics.time', clock),
              patch('conversation_worker.asyncio', Mock(wraps=asyncio, sleep=sleep)),
              diagnostics.request('warm') as trace):
            async with w.lock:
                task = asyncio.create_task(w._prefill())
                await asyncio.sleep(0)
                await asyncio.sleep(0)  # Let the prefill yield and queue behind the request.
                advance(7)
            await task
            self.assertEqual(clock.monotonic() - trace.started, 123.5)
        self.assertEqual(trace.times['ожидание запроса'], 7)
        self.assertEqual(trace.times['каталог HA'], 50)
        self.assertEqual(trace.times['окно диалога'], 44.75)  # Indexing consumed the first 250 ms.
        self.assertEqual(trace.times['индекс KV'], .25)
        self.assertEqual(trace.times['ожидание HA · загрузка LLM'], 8)
        self.assertEqual(trace.times['ожидание HA · подготовка KV'], 5)
        self.assertEqual(trace.times['выгрузка LLM'], 3)
        self.assertEqual(w.status()['startup_seconds'], 4)
        self.assertEqual(w.status()['warmup']['seconds'], 1.75)

    async def test_request_recovers_failed_prefill_and_refresh_keeps_first_measurement(self):
        w = await self.create(0, rooms=('A',))
        clock = Mock()
        clock.monotonic.return_value = 100.

        async def transfer(*args):
            clock.monotonic.return_value += 2 if w.requests == 1 else 9
            return await self.transfer(*args)

        def offline():
            clock.monotonic.return_value += 50
            raise TimeoutError()

        with patch('diagnostics.time', clock):
            w.api.snapshot.side_effect = offline
            w.start()
            await w.preload
            self.assertEqual(w.status()['warmup']['state'], 'error')
            self.assertIsNone(w.status()['warmup']['seconds'])
            w.api.snapshot.side_effect = None
            w.backend.warm.side_effect = transfer
            await w.ask('test', {})
            self.assertEqual(w.status()['warmup'], dict(state='complete', done=1, total=1, seconds=2.))
            w.api.warm_rooms = ('B', 'A')
            w.api.snapshot.return_value[0]['name'] = 'renamed'
            await w.ask('test', {})
            await w.preload
            self.assertEqual(w.status()['warmup'], dict(state='complete', done=2, total=2, seconds=2.))

    async def test_only_successful_work_for_the_current_plan_counts(self):
        for renamed in (False, True):
            w = await self.create(60, rooms=('B', 'A'))
            clock = Mock()
            clock.monotonic.return_value = 100.

            async def transfer(room, gender, fd):
                if room == 'A' and not w.requests:
                    clock.monotonic.return_value += 50
                    raise TimeoutError()
                clock.monotonic.return_value += 4 if not w.requests else 1
                return await self.transfer(room, gender, fd)

            with patch('diagnostics.time', clock):
                w.backend.warm.side_effect = transfer
                w.start()
                await w.preload
                self.assertEqual(w.status()['warmup']['state'], 'partial')
                self.assertIsNone(w.status()['warmup']['seconds'])
                if renamed:
                    w.api.snapshot.return_value[0]['name'] = 'renamed'
                else:
                    # A new room without a satellite does not change the plan.
                    w.api.area_names = frozenset(('A', 'B', 'C'))
                await w.ask('test', {})
                await w.preload
                # Original B + requested A, or entirely new A + B + newly restored A.
                self.assertEqual(w.status()['warmup']['seconds'], 3. if renamed else 5.)

    async def test_resident_restore_when_first_catalog_failed(self):
        with tempfile.TemporaryDirectory() as folder:
            first = await self.create(60, root=Path(folder))
            first.start()
            await first.preload
            await first.close()
            w = await self.create(0, root=Path(folder))
            w.api.snapshot.side_effect = TimeoutError()
            w.start()
            await w.preload
            self.assertIsNone(w.status()['warmup']['seconds'])
            with patch('diagnostics.time') as clock:
                clock.monotonic.return_value = 10.
                async def restore(*args):
                    clock.monotonic.return_value += .75
                    return await self.transfer(*args)
                w.backend.warm.side_effect = restore
                await w.ask('test', {})
            self.assertEqual((w.hits, w.saves), (1, 0))
            self.assertEqual(w.status()['warmup']['seconds'], .75)

    async def test_user_interrupt_resumes_and_defers_expired_timer(self):
        w = await self.create(.025, rooms=('A','B','C','D'))
        start, release = asyncio.Event(), asyncio.Event()
        async def hold(room, gender, fd):
            if room == 'A':
                start.set()
                await release.wait()
            if room == 'B':
                await asyncio.sleep(.06)
                self.assertIsNone(w.timer)
                self.assertEqual(w.pid, 42)
            return await self.transfer(room, gender, fd)
        w.backend.warm.side_effect = hold
        w.start()
        await asyncio.wait_for(start.wait(), 2)
        user = asyncio.create_task(w.ask('test', {}))
        await asyncio.sleep(0)
        release.set()
        await user
        self.assertEqual(w.room, 'D')
        self.assertTrue(w.warming)
        w.set_idle(.01)
        expiry = asyncio.create_task(w._unload_if_idle())
        await asyncio.wait_for(w.preload, 2)
        await expiry
        self.assertEqual(w.status()['warmup']['state'], 'complete')
        self.assertEqual([x.args[0] for x in w.backend.warm.await_args_list],list('ADBCD'))
        self.assertEqual((w.saves,w.hits), (4,1))
        await asyncio.sleep(.06)
        self.assertIsNone(w.pid)
        w.backend.open.assert_awaited_once()

    async def test_restart_repairs_only_missing_variant(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first = await self.create(60, root=root, auto_gender=True, rooms=('B','A'))
            first.start()
            await first.preload
            await first.close()
            first.scenes.path(('B','male')).unlink()
            stale = first.scenes.root / '.scene-test.tmp'
            stale.write_bytes(b'partial')
            second = await self.create(60, root=root, auto_gender=True, rooms=('B','A'))
            second.start()
            await second.preload
            self.assertEqual(second.backend.warm.await_count, 1)
            self.assertEqual(second.backend.warm.call_args.args[:2], ('B','male'))
            self.assertEqual((second.saves, second.hits), (1, 0))
            self.assertEqual(second.status()['scene_count'], 4)
            self.assertFalse(stale.exists())
            self.assertIsNone(second.pid)

    async def test_catalog_refresh_preserves_dialogue_before_background_work(self):
        w = await self.create(0, rooms=('B','A'))
        w.start()
        await w.preload
        old = set(w.scenes.root.iterdir())
        w.api.snapshot.return_value[0]['name'] = 'renamed'
        async def turn(*args, **kwargs):
            w.backend.follow = True
            w.backend.context = ('conversation', None, None, 'A')
            # Simulate the last part of the SDK's 45-second follow-up window.
            w.backend.last = asyncio.get_running_loop().time() - 44.8
            return Reply('ok',True)
        w.backend.ask.side_effect = turn
        await w.ask('test', {'conversation_id':'conversation'})
        await asyncio.sleep(.035)
        self.assertTrue(w.warming)
        self.assertEqual(w.room, 'A')
        self.assertEqual(w.saves, 3)
        self.assertFalse(old.intersection(w.scenes.root.iterdir()))
        await asyncio.wait_for(w.preload, 2)
        self.assertEqual((w.room,w.saves,w.hits), ('A',4,1))
        self.assertEqual(w.status()['warmup']['state'], 'complete')

    async def test_cache_survives_timer(self):
        worker = await self.create(.04)
        worker.start()
        await worker.preload
        self.assertFalse(worker.pid)
        self.assertEqual(worker.requests, 0)
        initial = worker.status()['warmup']
        self.assertEqual(initial['state'], 'complete')
        await worker.ask('test', {})
        self.assertEqual(worker.pid, 42)
        self.assertEqual(worker.hits, 1)
        await asyncio.sleep(.1)
        self.assertIsNone(worker.pid)
        self.assertEqual(worker.status()['warmup'],initial)
        worker.api.close.assert_not_called()
        self.assertEqual(len(worker.scenes.sizes), 1)
        self.assertNotIn("active_gender", worker.status())

    async def test_state_changes_keep_scene_but_rename_reopens(self):
        worker = await self.create(0)
        worker.start()
        await worker.preload
        row = worker.api.snapshot.return_value[0]
        row['state'] = 'on'
        await worker.ask('test', {})
        worker.backend.open.assert_awaited_once()
        row['name'] = 'new name'
        await worker.ask('test', {})
        self.assertEqual(worker.backend.open.await_count, 2)
        self.assertEqual(worker.backend.warm.await_count, 2)

    async def test_failed_action_not_replayed(self):
        worker = await self.create(1)
        worker.start()
        await worker.preload
        worker.backend.ask.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await worker.ask('test', {})
        self.assertFalse(worker.pid)
        worker.backend.ask.assert_awaited_once()
        self.assertEqual(worker.failures, 1)

    async def test_resident_no_duplicate_warmup(self):
        worker = await self.create(0)
        worker.start()
        await worker.preload
        self.assertEqual(worker.pid, 42)
        await worker.ask('test', {})
        worker.backend.warm.assert_awaited_once()
        worker.backend.ask.assert_awaited_once()
        self.assertIsNone(worker.timer)


if __name__ == '__main__':
    unittest.main()
