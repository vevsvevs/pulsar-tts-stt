"""One resident SDK context, a disk index and a persistent Assist session."""
import asyncio
import contextlib
import logging
import time
import diagnostics
import gigaedge_models as models

from assist_session import AssistSession
from gigaedge_conversation import Backend
from ha_assist import HA_TOKEN_ENV, HA_URL_ENV
from scene_store import Scenes
from worker import Worker

LOG = logging.getLogger('pulsar.conversation')


class ConversationWorker(Worker):
    """Keep the gateway's request/idle semantics, isolate inference in the C++ child."""

    def __init__(self, directory, idle, model, threads, persona, token, env, *,
                 auto_gender=False, default_area='', on_removed=None):
        super().__init__('conversation', 'GigaEdge LLM', directory, idle, (str(model), str(threads)))
        self.api = AssistSession(env.get(HA_TOKEN_ENV, token), env.get(HA_URL_ENV), token,
                                 default_area=default_area, on_removed=on_removed)
        self.default_gender, self.pronoun = persona
        self.auto_gender = auto_gender
        self.hint_voice = None
        self.voice_fallbacks = 0
        self.gender = None
        self.scenes = Scenes(models.CACHE / 'scenes', env.get(HA_URL_ENV), self.pronoun)
        self.plan = ()
        self.areas = None
        self.last_key = None
        self.warming = False
        self._opening = False
        self.backend = Backend(model, threads, api=self.api, persona=persona)
        self.preload = self.startup_load = None
        self.warmup_status = dict(state='pending', done=0, total=0, seconds=None)
        self._initial_kv = 0.
        self.room = self.layout = None
        self.hits = self.saves = self.waiting = 0

    def start(self):
        self.api.start()
        self._resume()

    def _resume(self):
        if not self.warming and not self.closing:
            self._cancel_timer()
            self.warming = True
            self.preload = asyncio.create_task(self._preload())

    def _schedule(self, preserve=False):
        if self.warming:
            self._cancel_timer()
            if not preserve:
                self.idle_since = asyncio.get_running_loop().time()
            return
        super()._schedule(preserve)

    async def _unload_if_idle(self):
        # An expiry callback might already have been queued before a new warmup.
        async with self.lock:
            if not self.warming and not self.waiting and not self.active and self.timer is None and self.idle:
                await self._stop('простой')

    @staticmethod
    def _layout(rows):
        # Current values belong to live tool reads. Structural changes must be
        # visible even between the SDK's own periodic catalog refreshes.
        return [(r['id'], r['name'], r['area'], r['aliases'], r['area_aliases'],
                 r['attributes'].get('device_class'), r['attributes'].get('unit_of_measurement'))
                for r in rows]

    async def _catalog(self, rows):
        layout = self._layout(rows)
        rooms = [r for r in self.api.warm_rooms if r] or ['']
        genders = [self.default_gender]
        if self.auto_gender:
            genders.insert(0, 'male' if self.default_gender == 'female' else 'female')
        plan = tuple((room, gender) for room in rooms for gender in genders)
        areas = self.api.area_names
        if (self.layout, self.plan, self.areas) == (layout, plan, areas) and self.scenes.generation:
            return
        if self.layout is not None and self.layout != layout:
            diagnostics.emit('KV · структура каталога Assist изменилась, проверка снимков')
        if self.pid and (self.layout != layout or (self.room and areas is not None and self.room not in areas)):
            await self._stop('изменилась структура каталога')
        # Retain compatible on-demand snapshots too. A room without a satellite
        # can still be resolved from the device_id on a later request.
        allowed = set(areas or ()) | set(rooms)
        if not self.api.default_room:
            allowed.add('')
        keys = {(room, gender) for room in allowed for gender in genders}
        if self.last_key not in keys:
            self.last_key = None
        with diagnostics.model_phase('индекс KV') as phase:
            await self.scenes.index(layout, keys)
        # A new plan supersedes any unfinished one. The first completed
        # measurement belongs to this worker, even after a catalog refresh.
        if self.warmup_status['seconds'] is None:
            if self.layout != layout or self.plan != plan:
                self._initial_kv = 0.
            if self.scenes.generation:
                self._initial_kv += phase.seconds
        self.layout, self.plan, self.areas = layout, plan, areas
        self.warmup_status.update(total=len(plan))
        self._progress()

    def _progress(self):
        done = sum(key in self.scenes.sizes for key in self.plan)
        self.warmup_status['done'] = done
        return done

    def _complete(self):
        self.warmup_status['state'] = 'complete'
        if self.warmup_status['seconds'] is None:
            self.warmup_status['seconds'] = round(self._initial_kv, 2)
            diagnostics.field('первичный прогрев', diagnostics.duration(self._initial_kv))

    async def _open(self):
        self.started = time.monotonic()
        self._opening = True
        try:
            with diagnostics.model_phase('загрузка LLM', 180, api=self.api) as phase:
                await self.backend.open()
        finally:
            self._opening = False
        self.process = self.backend.bridge.process
        self.last_load = phase.seconds
        diagnostics.emit(f'LLM загружена за {self.last_load:.3f} с')
        self.room = self.gender = None

    async def _prepare(self, key, rows, *, background=False):
        room, gender = key
        self.backend.persona = (gender, self.pronoun)
        if not self.pid:
            await self._open()
        if (self.room, self.gender) != key and (rows or self.gender is not None):
            indexed = key in self.scenes.sizes
            with diagnostics.model_phase('подготовка KV', api=self.api) as phase:
                result = await self.scenes.warm(self.backend, key)
            if self.warmup_status['seconds'] is None and key in self.plan:
                # A request can fill a missing snapshot or finish a resident
                # startup after HA recovers. Exclude ordinary request hits.
                restored = result == 1 and (background or (
                    not self.idle and not self.warming and
                    all(k in self.scenes.sizes for k in self.plan)))
                if result == 2 or restored:
                    self._initial_kv += phase.seconds
            state = {0: 'ошибка прогрева', 1: 'с диска', 2: 'пересоздан' if indexed else 'создан',
                     3: 'без сохранения'}[result]
            diagnostics.field('KV', state)
            if result in (0, 3) or (indexed and result == 2):
                diagnostics.emit('KV · ' + state)
            if result == 0:
                # A failed speculative warm must not strand the next real turn.
                await self._stop('ошибка прогрева')
                await self._open()
            self.hits += int(result == 1)
            self.saves += int(result == 2)
        else:
            diagnostics.field('KV', 'активный' if self.gender is not None else 'нет сущностей')
        self.room, self.gender = key
        self.ready = True

    async def _warm_one(self, key, rows):
        try:
            await self._prepare(key, rows, background=True)
        except BaseException:
            await self._stop()
            raise

    async def _preload(self):
        # Assist connects immediately. Only the initial speculative prefill
        # queues behind the speech probes, outside of the KV timing interval.
        if self.startup_load is not None:
            async with self.startup_load:
                self.startup_load = None
        with diagnostics.request('warm') as trace:
            try:
                await self._prefill()
            except asyncio.CancelledError:
                trace.failure = 'отменён'
                raise
            finally:
                status = self.warmup_status
                trace.fields.update({'снимков': f"{status['done']}/{status['total']}",
                                     'прогрев': status['state'],
                                     'на диске': f'{sum(self.scenes.sizes.values())/2**20:.1f} МиБ'})
                if status['state'] in ('partial', 'error'):
                    trace.warnings.append('прогрев не завершён')

    async def _prefill(self):
        progress = self.warmup_status
        progress['state'] = 'running'
        attempted = set()
        try:
            while not self.closing:
                # Yield at every snapshot boundary. Never reset a live SDK
                # dialogue to work on another room, even on a short idle timer.
                await asyncio.sleep(0)
                delay = 0
                queued = time.monotonic()
                async with self.lock:
                    trace = diagnostics.current()
                    if trace:
                        trace.add('ожидание запроса', time.monotonic() - queued)
                    if self.closing or self.waiting:
                        continue
                    with diagnostics.phase('каталог HA'):
                        rows = await asyncio.to_thread(self.api.snapshot)
                    await self._catalog(rows)
                    pending = next((k for k in self.plan if k not in self.scenes.sizes
                                    and (self.scenes.generation, k) not in attempted), None)
                    target = self.last_key or self.plan[-1]
                    if pending is None:
                        # A worker recreated within one app session can reuse
                        # its snapshots. Keep the requested or default context
                        # loaded if the model should remain resident.
                        if (not self.idle or self.last_key) and (self.room, self.gender) != target:
                            await self._warm_one(target, rows)
                        if self.idle and not self.requests and not self.waiting:
                            await self._stop('завершён начальный прогрев')
                        if self._progress() == len(self.plan):
                            self._complete()
                        else:
                            progress['state'] = 'partial' if progress['done'] else 'error'
                        return
                    if self.backend.context or self.backend.follow:
                        delay = self.backend.last + 45 - time.monotonic()
                    if delay <= 0:
                        attempted.add((self.scenes.generation, pending))
                        await self._warm_one(pending, rows)
                        self._progress()
                if delay > 0:
                    with diagnostics.phase('окно диалога'):
                        await asyncio.sleep(delay)
        except Exception as exc:
            progress['state'] = 'partial' if progress['done'] else 'error'
            diagnostics.failure(exc)
            LOG.warning('Pulsar Conversation · прогрев недоступен (%s), повтор при обращении',
                        type(exc).__name__)
        finally:
            self.warming = False
            if not self.closing:
                self._schedule(preserve=True)

    async def ask(self, text, context):
        queued = time.monotonic()
        self.waiting += 1
        try:
            async with self.lock:
                trace = diagnostics.current()
                if trace:
                    trace.add('очередь', time.monotonic() - queued)
                    trace.stage = 'подготовка LLM'
                    trace.fields['модель'] = 'в памяти' if self.pid else 'холодный запуск'
                if self.closing:
                    raise RuntimeError('Agent closed')
                self._cancel_timer()
                self.active += 1
                self.requests += 1
                try:
                    with diagnostics.phase('каталог HA'):
                        room, rows = await asyncio.to_thread(self.api.snapshot_for, context)
                    diagnostics.field('сущностей', len(rows))
                    source = 'настройки'
                    gender = self.default_gender
                    if not self.auto_gender and self.hint_voice and context and context.get('conversation_id'):
                        # A fixed persona never waits for optional voice discovery.
                        self.hint_voice(intent={k: context.get(k) for k in
                                               ('conversation_id', 'satellite_id', 'device_id')})
                    if self.auto_gender:
                        with diagnostics.phase('поиск голоса'):
                            if self.hint_voice and context and context.get('conversation_id'):
                                detected, voice = await asyncio.to_thread(self.api.resolve_voice, context)
                                if voice:
                                    self.hint_voice(voice)
                            else:
                                detected = await asyncio.to_thread(self.api.resolve_gender, context)
                        source = 'Assist' if detected else 'резервный голос'
                        if detected:
                            gender = detected
                        else:
                            self.voice_fallbacks += 1
                    diagnostics.field('род', f'{gender} ({source})')
                    await self._catalog(rows)
                    self.last_key = (room, gender)
                    await self._prepare(self.last_key, rows)
                    if self._progress() < len(self.plan):
                        self._resume()
                    elif not self.warming:
                        self._complete()
                    with diagnostics.model_phase('ответ LLM', api=self.api):
                        return await self.backend.ask(text, context, room=room)
                except BaseException:
                    self.failures += 1
                    await self._stop('сбой или отмена запроса')
                    raise
                finally:
                    self.active -= 1
                    self._schedule()
        finally:
            self.waiting -= 1

    async def _stop(self, reason='остановка'):
        was_running = self.process is not None
        self._cancel_timer()
        self.stopping = True
        self.ready = False
        try:
            with diagnostics.phase('выгрузка LLM'):
                await self.backend.close()
        finally:
            self.process = self.room = self.gender = None
            self.stopping = False
            if was_running:
                diagnostics.emit(f'LLM выгружена · {reason}')

    def status(self):
        result = super().status()
        if self._opening:
            # The bridge owns the child until the native handshake completes.
            # Let the monitor sample its memory without marking the LLM ready.
            bridge = self.backend.bridge
            proc = bridge.process if bridge is not None else None
            result['state'] = 'loading'
            result['pid'] = proc.pid if proc is not None and proc.returncode is None else None
        elif self.preload and not self.preload.done() and not self.requests:
            result['state'] = 'loading'
        result['warmup'] = dict(self.warmup_status)
        result['default_room'] = self.api.default_room
        result['area_pending'] = bool(self.api.default_area and self.api.areas is None)
        sizes = self.scenes.sizes
        if self.pid and self.gender:
            result.update(active_room=self.room, active_gender=self.gender)
        if self.auto_gender:
            result['voice_fallbacks'] = self.voice_fallbacks
        result.update(scene_bytes=sum(sizes.values()), scene_count=len(sizes),
                      scene_hits=self.hits, scene_saves=self.saves)
        return result

    async def close(self):
        self.closing = True
        if self.preload and not self.preload.done():
            self.preload.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.preload
        try:
            await super().close()
        finally:
            await asyncio.to_thread(self.api.close)
