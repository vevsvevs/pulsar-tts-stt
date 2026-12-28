"""A single HA WebSocket per enabled agent, independent of native inference."""
import contextlib
import json
import select
import threading
import time
import diagnostics

from gigaedge_models import VOICES
from ha_assist import (ATTRIBUTES, DOMAINS, AssistCore, CatalogError, area_index, catalog,
                       catalog_error, source_room)


PIPELINES = 'assist_pipeline/pipeline/list'
DEBUG = 'assist_pipeline/pipeline_debug/'
VOICE_GENDER = {name: 'male' if speaker == 2 else 'female' for name, speaker in VOICES.values()}


def pipeline_gender(context, agents, request, finished):
    """Match one live Assist intent. Never persist debug events or map a dialogue to a voice."""
    cid = context.get('conversation_id')
    if not agents or not isinstance(cid, str) or not cid:
        return None
    pipelines = {p['id']: p for p in request(PIPELINES)['pipelines']
                 if p['conversation_engine'] in agents}
    if not pipelines or len(pipelines) > 16:
        return None
    runs = []
    for pid in pipelines:
        for run in request(DEBUG+'list', pipeline_id=pid)['pipeline_runs']:
            runs.append((run['timestamp'], pid, run['pipeline_run_id']))
    # Only keep opaque IDs known to be finished and still in HA's bounded history.
    finished.intersection_update((p, r) for _, p, r in runs)
    candidates = [row for row in sorted(runs, reverse=True) if row[1:] not in finished]
    match = None
    for _, pid, run in candidates[:12]:
        trace = request(DEBUG+'get', pipeline_id=pid, pipeline_run_id=run)
        if not trace:
            continue
        events = {event['type']: event.get('data') for event in trace['events']}
        if {'intent-end', 'run-end', 'error'}.intersection(events):
            finished.add((pid, run))
            continue
        start, intent = events.get('run-start') or {}, events.get('intent-start') or {}
        if (start.get('pipeline') != pid or start.get('conversation_id') != cid or
                intent.get('conversation_id') != cid or
                intent.get('engine') != pipelines[pid]['conversation_engine'] or
                any(intent.get(k) != context.get(k) for k in ('device_id', 'satellite_id'))):
            continue
        if match is not None:
            return None
        match = pipelines[pid]
    if match and match.get('tts_engine'):
        return VOICE_GENDER.get(match.get('tts_voice'))
    return None


class AssistSession(AssistCore):
    """Serialize all reads, including the idle event pump, under one lock.

    A request/reply also drains events which preceded the reply. Never reuse
    registries or states across a connection loss, or retry an HA action.
    """
    REGISTRIES = ('entity', 'device', 'area')
    CHECK_INTERVAL = 25

    def __init__(self, token, url, supervisor_token, *, default_area='', on_removed=None):
        super().__init__(token, url, supervisor_token)
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.offline = False
        self.thread = None
        self.ws = self.session = self.recv = None
        self.registries = {}
        self.revision = dict.fromkeys(self.REGISTRIES, 0)
        self.states = {}
        self.tracked = set()
        self.connections = self.registry_reads = 0
        self.finished = set()
        self.area_names = None
        self.warm_rooms = ()
        self._room_revision = None
        self.areas = None
        self.default_area = default_area
        self.on_removed = on_removed

    @property
    def default_room(self):
        return (self.areas or {}).get(self.default_area, '')

    def _forget_area(self):
        removed, self.default_area = self.default_area, ''
        if removed:
            diagnostics.emit('Assist · помещение по умолчанию удалено, выберите новое в настройках')
        if self.on_removed and removed:
            self.on_removed(removed)

    def _publish_areas(self, rows):
        # Replace the complete index atomically, retaining it during outages.
        self.areas = area_index(rows)
        self.area_names = frozenset(self.areas.values())
        if self.default_area and self.default_area not in self.areas:
            self._forget_area()

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._pump, name='assist-events', daemon=True)
            self.thread.start()

    def close(self):
        self.stopped.set()
        with self.lock:
            self._drop()
        if self.thread:
            self.thread.join(timeout=2)

    def _drop(self, error=None):
        if not self.stopped.is_set() and not self.offline:
            self.offline = True
            diagnostics.emit('Assist · потеряно соединение с HA · ' +
                             (diagnostics.code(error) if error else 'переподключение'))
        if self.session is not None:
            with contextlib.suppress(Exception):
                self.session.__exit__(None, None, None)
        self.ws = self.session = self.recv = None
        self.registries.clear()
        self.states.clear()
        self.tracked.clear()
        self.finished.clear()

    def _connect(self):
        if self.stopped.is_set():
            raise CatalogError('HA_CONNECT')
        self.session = self._session()
        self.ws, self.recv = self.session.__enter__()
        self.connections += 1
        self.serial = 0
        self.state_id = None
        self.registry_ids = {}
        self.checked = time.monotonic()
        for name in self.REGISTRIES:
            self.registry_ids[self.serial+1] = name
            self._send('subscribe_events', event_type=name+'_registry_updated')

    def _event(self, message):
        event = message['event']
        number = message['id']
        if number in self.registry_ids:
            name = self.registry_ids[number]
            self.revision[name] += 1
            self.registries.pop(name, None)
            if name == 'area' and self.default_area:
                data = event.get('data', {})
                if data.get('action') == 'remove' and data.get('area_id') == self.default_area:
                    self._forget_area()
            return
        if number != self.state_id or not isinstance(event, dict):
            raise CatalogError('HA_REPLY')
        for key in event.get('r', ()):
            self.states.pop(key, None)
        for key, row in event.get('a', {}).items():
            self.states[key] = dict(entity_id=key, state=row['s'],
                                    attributes=self._attrs(row.get('a', {})))
        for key, delta in event.get('c', {}).items():
            state = self.states[key]
            additions = delta.get('+', {})
            if 's' in additions:
                state['state'] = additions['s']
            attributes = state['attributes']
            attributes.update(self._attrs(additions.get('a', {})))
            for name in delta.get('-', {}).get('a', ()):
                attributes.pop(name, None)

    @staticmethod
    def _attrs(values):
        return {k: v for k, v in values.items() if k == 'friendly_name' or k in ATTRIBUTES}

    def _send(self, command, *, deadline=None, **args):
        trace = diagnostics.current()
        if not trace:
            return self._exchange(command, deadline=deadline, **args)
        label = ('права Assist' if command == 'homeassistant/expose_entity/list' else
                 'реестры HA' if command.startswith('config/') else
                 'голос HA' if command.startswith('assist_pipeline/') else 'обмен HA')
        start = time.monotonic()
        try:
            return self._exchange(command, deadline=deadline, **args)
        except Exception as exc:
            trace.fields['ошибка HA'] = label + ' ' + diagnostics.code(exc)
            raise
        finally:
            trace.add(label, time.monotonic() - start)

    def _exchange(self, command, *, deadline=None, **args):
        if deadline is not None:
            self.ws.settimeout(max(.001, deadline - time.monotonic()))
        self.serial += 1
        self.ws.send(json.dumps(dict(id=self.serial, type=command, **args)))
        until = deadline or (time.monotonic() + 8)
        while not self.stopped.is_set() and time.monotonic() < until:
            if deadline is not None:
                self.ws.settimeout(max(.001, until - time.monotonic()))
            reply = self.recv()
            if reply.get('type') == 'event':
                self._event(reply)
                continue
            if reply.get('id') != self.serial:
                raise CatalogError('HA_REPLY', command)
            self.checked = time.monotonic()
            if command == 'ping' and reply.get('type') == 'pong':
                return None
            if reply.get('type') != 'result' or not reply.get('success'):
                raise CatalogError('HA_REQUEST', command)
            return reply['result']
        raise CatalogError('HA_TIMEOUT', command)

    def resolve_gender(self, context):
        # Optional admin diagnostics share the event stream and never authorise tools.
        with self.lock:
            if not self.ws or self.stopped.is_set():
                return None
            agents = {e['entity_id'] for e in self.registries.get('entity', ())
                      if e.get('platform') == 'wyoming' and not e.get('disabled_by')
                      and e.get('entity_id', '').startswith('conversation.')}
            deadline = time.monotonic() + .15
            timeout = self.ws.gettimeout()

            def request(command, **args):
                if time.monotonic() >= deadline:
                    raise TimeoutError
                try:
                    return self._send(command, deadline=deadline, **args)
                except CatalogError as exc:
                    # A clean denial leaves subscriptions intact. With a partial
                    # reply the stream must be resynchronised before any action.
                    if exc.code != 'HA_REQUEST':
                        self._drop()
                    raise
                except Exception:
                    self._drop()
                    raise

            try:
                return pipeline_gender(context, agents, request, self.finished)
            except Exception as exc:
                diagnostics.field('определение голоса', diagnostics.code(exc))
                return None
            finally:
                if self.ws:
                    self.ws.settimeout(timeout)

    def _subscribe(self, ids):
        if self.tracked == ids:
            return
        if self.state_id is not None:
            self._send('unsubscribe_events', subscription=self.state_id)
        self.tracked = ids
        self.states.clear()
        self.state_id = None
        if not ids:  # an empty filter would subscribe to the entire house
            return
        self.state_id = self.serial+1
        self._send('subscribe_entities', entity_ids=sorted(ids))
        # HA sends an initial snapshot and subsequent compressed deltas.
        # A round trip orders the snapshot before the first local read.
        self._send('ping')

    def _sync(self):
        if not self.ws:
            start = time.monotonic()
            self._connect()
            if diagnostics.current():
                diagnostics.current().add('соединение HA', time.monotonic()-start)
        for _ in range(3):
            for name in self.REGISTRIES:
                if name not in self.registries:
                    self.registry_reads += 1
                    revision = self.revision[name]
                    rows = self._send('config/'+name+'_registry/list')
                    # An event racing the list result must not be overwritten.
                    if self.revision[name] == revision:
                        if name == 'area':
                            self._publish_areas(rows)
                        self.registries[name] = rows
            exposed = self._send('homeassistant/expose_entity/list')['exposed_entities']
            self._subscribe({e for e, access in exposed.items()
                             if access.get('conversation') is True and e.split('.')[0] in DOMAINS})
            if len(self.registries) == len(self.REGISTRIES):
                if self.offline:
                    diagnostics.emit('Assist · соединение с HA восстановлено, каталог обновлён')
                    self.offline = False
                return exposed
        raise CatalogError('HA_REPLY', 'catalog')

    def _ready(self, timeout):
        pending = getattr(self.ws.sock, 'pending', None)
        return bool((pending and pending()) or select.select([self.ws.sock], [], [], timeout)[0])

    def _pump(self):
        # Never leave server frames queued for the lifetime of a sleeping LLM.
        retry = 1
        while not self.stopped.is_set():
            try:
                with self.lock:
                    try:
                        if not self.ws or 'area' not in self.registries:
                            # Refresh invalidated areas even while the model sleeps.
                            self._sync()
                        elif time.monotonic() - self.checked >= self.CHECK_INTERVAL:
                            self._send('ping')
                        elif self._ready(0):
                            self._event(self.recv())
                            continue
                        ws = self.ws
                    except Exception as exc:
                        self._drop(exc)
                        raise
                retry = 1
                # A concurrent query can replace the socket while select sleeps.
                # Only discard a broken connection while still owning its lock.
                with contextlib.suppress(OSError, ValueError, TypeError):
                    select.select([ws.sock], [], [], 0.5)
            except Exception:
                self.stopped.wait(retry)
                retry = min(30, retry*2)

    def _query(self, op):
        with self.lock:
            try:
                if self.stopped.is_set():
                    raise CatalogError('HA_CONNECT')
                exposure = self._sync()
                return op(exposure, *(self.registries[k] for k in self.REGISTRIES))
            except Exception as exc:
                self._drop(exc)
                raise catalog_error(exc, 'websocket') from None

    def snapshot_for(self, context):
        # Resolve the source and build the catalog in one ordered HA round trip.
        def collect(exposure, entities, devices, areas):
            room = source_room(context, entities, devices, areas) if context else ''
            if context is not None:
                diagnostics.field('помещение', 'источник' if room else
                                  'по умолчанию' if self.default_room else 'без привязки')
                room = room or self.default_room
            rows = catalog(exposure, entities, devices, areas,
                           [self.states[k] for k in sorted(self.states)])
            self._rooms(entities, devices, areas)
            return room, rows
        return self._query(collect)

    def snapshot(self):
        return self.snapshot_for(None)[1]

    def room(self, context):
        return self._query(lambda _, *rows: source_room(context, *rows) or self.default_room)

    def _rooms(self, entities, devices, areas):
        # Resolve the warmup plan from the same registry snapshot as the turn.
        default = self.default_room
        revision = (self.connections, *self.revision.values(), default)
        if revision != self._room_revision:
            rooms = []
            for entry in entities:
                key = entry.get('entity_id', '')
                if key.startswith('assist_satellite.') and not entry.get('disabled_by'):
                    room = source_room({'satellite_id': key}, entities, devices, areas)
                    if room and room != default and room not in rooms:
                        rooms.append(room)
            self.warm_rooms = (*rooms, default)
            self._room_revision = revision
        return list(self.warm_rooms)

    def rooms(self):
        return self._query(lambda _, *rows: self._rooms(*rows))
