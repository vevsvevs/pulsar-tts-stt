"""Stable Wyoming endpoint even when model workers are stopped."""

import asyncio
import contextlib
import logging
import os
import time
import diagnostics

from wyoming.error import Error
from wyoming.event import Event
from wyoming.event import async_read_event, async_write_event
from wyoming.info import Attribution, Info, TtsProgram, TtsVoice

from playback import History, PreRoll
from worker import ClientDisconnected, StartupReported, Worker
from gigaedge_models import VOICES

LOG = logging.getLogger('pulsar.gateway')
VOICE = 'ru_RU-alisa-medium'
ATTR = Attribution(name='Pulsar TTS/STT', url='https://github.com/vevsvevs/pulsar-tts-stt')


def error(code, text=None):
    return Error(code=code, text=text or code).event()


def _voice_log(stage, message):
    if diagnostics.DETAIL:
        diagnostics.emit(f'TTS · {stage} · {message}')


def information(tts, stt, conversation=None):
    info = Info()
    if tts:
        name = 'Pulsar TTS' + (' Dev' if os.getenv('PULSAR_CHANNEL') == 'dev' else '')
        voices = [
            TtsVoice(name=voice_id, description=label, installed=True, version=None, languages=['ru'],
                     attribution=ATTR if speaker is None else Attribution(
                         name='GigaChat Team', url='https://huggingface.co/ai-sage/GigaEdge-Models'))
            for label, (voice_id, speaker) in VOICES.items()
        ]
        info.tts = [TtsProgram(name=name, description=name, attribution=ATTR, installed=True,
                               version=None, voices=voices, supports_synthesize_streaming=True)]
    if conversation is not None:
        info.handle = [conversation]
    return stt.describe(info.event()) if stt else info.event()


class VoiceRouter:
    """One independent cache per engine family; zero retains both once used.

    Global request lease still prevents interrupting a stream and respects
    the selected total TTS CPU thread budget. No model loads during discovery.
    """
    def __init__(self, directory, idle, default='Alisa', worker_factory=Worker, prepared=False, frontend=None,
                 giga_frontend=None):
        self.directory, self.idle, self.default = directory, idle, default
        self.factory = worker_factory
        self.prepared = prepared
        self.lock = asyncio.Lock()
        self.label = default
        self.family = self._family(default)
        self.frontend = frontend
        self.giga_frontend = giga_frontend
        self.workers = {family: self._worker(family) for family in ('Alisa', 'GigaEdge')}
        self.labels = {'Alisa': 'Alisa', 'GigaEdge': 'GigaEdge'}
        self.labels[self.family] = default
        self.frontend_changed = asyncio.Event()
        self.starting_text = set()
        self.preparing = set()
        self.bind(frontend, giga_frontend)

    def bind(self, frontend, giga_frontend=None):
        # Native VITS consumes its own structured tokens. Only an external
        # profile crosses the text socket before a GigaEdge voice request.
        self.frontend = frontend
        self.giga_frontend = giga_frontend
        self.frontends = tuple(dict.fromkeys(t for t in (frontend, giga_frontend) if t))
        for text in self.frontends:
            text.users = {}
        for family, voice in self.workers.items():
            text = self.text_for(family)
            if isinstance(voice, SharedVoice):
                text = voice.owner
            if text:
                text.users[family] = voice
            voice.on_stopped = self.frontend_changed.set

    def text_for(self, family):
        return self.frontend if family == 'Alisa' else self.giga_frontend

    async def reconcile_frontend(self):
        """Last-model release wakes us; the periodic check also catches crashes.

        The route lock covers text preparation before acoustic startup and
        every streaming chunk. Never stop a frontend reserved by a TTS request.
        No other engine or discovery activity participates in this policy.
        """
        if self.frontend is None:
            return
        while True:
            try:
                await asyncio.wait_for(self.frontend_changed.wait(), 1)
            except TimeoutError:
                pass
            self.frontend_changed.clear()
            async with self.lock:
                await self._release_unused_frontend()

    async def _release_unused_frontend(self):
        """Called under the route lock, including before startup hands off to the LLM."""
        for text in self.frontends:
            if (text.resident and not text.active and text not in self.starting_text
                    and self.preparing.isdisjoint(text.users)
                    and not any(w.resident or w.active or w.stopping for w in text.users.values())):
                await text.release_unused()

    async def prepare_voices(self):
        """Warm each family once, sharing the frontend and respecting live requests."""
        first = self._family(self.default)
        self.preparing.update(self.workers)
        try:
            for family in dict.fromkeys((first, *self.workers)):
                worker = self.workers[family]
                try:
                    async with self.lock:
                        if worker.requests or worker.active or worker.closing:
                            self.preparing.discard(family)
                            continue
                        text = self.text_for(family)
                        if text:
                            await text.warmup()
                        await worker.preload_model()
                except Exception as exc:
                    diagnostics.emit(f'TTS · подготовка {family} · ' + diagnostics.code(exc)
                                     + ' · повтор при синтезе')
                # A queued synthesis gets the model before any immediate release.
                await asyncio.sleep(0)
                async with self.lock:
                    self.preparing.discard(family)
                    await worker.finish_startup()
                    await self._release_unused_frontend()
        finally:
            self.preparing.clear()
            self.frontend_changed.set()

    @staticmethod
    def _family(label):
        return 'Alisa' if VOICES[label][1] is None else 'GigaEdge'

    def _worker(self, family):
        if (family == 'GigaEdge' and self.factory is Worker and
                self.giga_frontend is None and self.frontend is not None and
                self.frontend.profile == 'gigaedge'):
            return SharedVoice(self.frontend, self.directory, self.idle)
        prepared = self.prepared if family == 'Alisa' else self.giga_frontend is not None
        return self.factory('tts', family, self.directory, self.idle,
                            (family, '--prepared') if prepared else (family,),
                            startup_timeout=600, socket_id='tts-' + family.lower())

    async def prefetch(self, voice, *, recording=None):
        """Start the hinted family only. Actual requests retain routing priority."""
        stage = 'запись' if recording is not None else 'диалог'
        family = next((self._family(k) for k, (name, _) in VOICES.items() if name == voice), None)
        if family in self.preparing:
            # A matching startup load is in progress or next in line. Its
            # completion should start the hint TTL instead of evicting it.
            worker = self.workers[family]
            if not worker.requests:
                worker.prefetched = True
            return
        if not family or self.lock.locked():
            # Never initiate a speculative SDK attach between two chunks of
            # an active utterance, even when it uses a different voice.
            _voice_log(stage, 'синтез занят' if family else 'неизвестный голос')
            return
        worker = self.workers[family]
        if worker.model_loaded or worker.active or worker.stopping or worker.closing:
            _voice_log(stage, f'модель {family} уже загружена или занята')
            return
        started = time.monotonic()
        text = None
        owner = self.text_for(family)
        if owner:
            if owner in self.starting_text:
                _voice_log(stage, 'текстовый конвейер уже запускается')
                return
            self.starting_text.add(owner)
            text = asyncio.create_task(owner.warmup())
        try:
            if text and recording and not owner.resident:
                from cpu_limits import thread_limit
                # Limit cold startup to two concurrent model loaders on small
                # CPUs. Real TTS requests never have to wait for this gate.
                if thread_limit() <= 2:
                    _voice_log(stage, f'{family} ждёт загрузки STT или обработки текста')
                    while recording.active and not text.done():
                        recording._capture_model_ready()
                        if recording.model_measured or recording.closing:
                            break
                        await asyncio.sleep(.035)
                    if worker.model_loaded or worker.active or worker.stopping or worker.closing or self.lock.locked():
                        _voice_log(stage, f'{family} уже загружена или занята')
                        return
            _voice_log(stage, f'начало загрузки {family}')
            async with worker.connection(count_request=False, prefetch=True) as (reader, writer):
                if family == 'Alisa':
                    async with asyncio.timeout(120):
                        await async_write_event(Event(type='pulsar-preload'), writer)
                        response = await async_read_event(reader)
                        if response is None or response.type != 'pulsar-ready':
                            raise RuntimeError('Alisa preload failed')
                    worker._capture_model_ready()
                if text:
                    await text
            diagnostics.emit(f'TTS · подготовка {family} · {diagnostics.duration(time.monotonic()-started)}')
        finally:
            if text:
                self.starting_text.discard(owner)
                text.cancel()
                await asyncio.gather(text, return_exceptions=True)
            self.frontend_changed.set()

    def select(self, event):
        voice = event.data.get('voice') or {}
        if not isinstance(voice, dict):
            raise ValueError('Invalid voice')
        name = voice.get('name')
        if name in (None, ''):
            return self.default
        for label, (voice_id, _) in VOICES.items():
            if name == voice_id:
                return label
        raise ValueError('Unknown voice')

    @contextlib.asynccontextmanager
    async def route(self, label):
        async with self.lock:
            family = self._family(label)
            # Each worker owns its own idle timer, including no timeout.
            # A request to Alisa does not reset or end GigaEdge's lease.
            self.family = family
            self.label = self.labels[family] = label
            try:
                yield self.workers[family]
            finally:
                self.frontend_changed.set()

    def status(self):
        models = {
            family: dict(worker.status(), model_family=family, label=self.labels[family])
            for family, worker in self.workers.items()
        }
        row = dict(models[self.family])
        loaded = [m for m in models.values() if m['pid'] is not None and m['state'] != 'unloaded']
        if len(loaded) > 1:
            row['label'] = 'Alisa + GigaEdge'
        row.update(models=list(models.values()),
                   active=sum(m['active'] for m in models.values()),
                   requests=sum(m['requests'] for m in models.values()),
                   failures=sum(m['failures'] for m in models.values()))
        # Another cached engine may still be resident while the latest is
        # unloaded (for example after an unsuccessful new load).
        states = {m['state'] for m in models.values()}
        for state in ('active', 'loading', 'unloading', 'idle', 'unloaded'):
            if state in states:
                row['state'] = state
                break
        return row

    async def close(self):
        async with self.lock:
            await asyncio.gather(*(worker.close() for worker in self.workers.values()))


class FrontendWorker(Worker):
    def __init__(self, directory, threads, profile='gigaedge'):
        super().__init__('frontend', 'Текстовый конвейер', directory, 0, (profile,),
                         startup_timeout=600, socket_id='frontend-' + profile)
        self.profile = profile
        self.threads = threads
        self.users = {}
        self.hosted_voice = False

    @property
    def shared(self):
        return len(self.users) > 1

    @property
    def used_by_client(self):
        # A shared GigaEdge voice runs in this process, but its public
        # requests are charged to the voice, never to the private SDK link.
        return super().used_by_client or any(w.requests for w in self.users.values())

    async def _stop(self, reason='простой'):
        await super()._stop(reason)
        self.hosted_voice = False

    async def release_unused(self):
        async with self.lock:
            if not self.active and self.resident:
                await self._release_models('все голоса выгружены')

    def status(self):
        consumers = [key for key, w in self.users.items() if w.resident or w.active or w.stopping]
        return dict(super().status(), threads=self.threads, profile=self.profile,
                    families=list(self.users), shared=self.shared, consumers=consumers if self.pid else [],
                    retained_gigaedge=self.suspended and self.hosted_voice)


class SharedVoice(Worker):
    """An independent acoustic lease, with no right to kill the text process."""
    def __init__(self, owner, directory, idle):
        super().__init__('tts', 'GigaEdge', directory, idle, ('GigaEdge',),
                         startup_timeout=600, socket_id='tts-gigaedge')
        self.owner = owner

    async def _release_models(self, reason='простой'):
        # This is a logical attachment, not an independent process. Its owner
        # handles text weights and process retention after the last user.
        await self._stop(reason)

    @staticmethod
    async def _command(reader, writer, attach):
        from frontend_pipeline import ATTACH, DETACH, U32
        async with asyncio.timeout(485 if attach else 95):
            writer.write(U32.pack(ATTACH if attach else DETACH))
            await writer.drain()
            if U32.unpack(await reader.readexactly(4))[0]:
                raise RuntimeError('SDK acoustic transition failed')

    async def _connect(self):
        if self.closing:
            raise RuntimeError('Voice is shutting down')
        cold = not self.pid or self.process is not self.owner.process or not self.ready
        if cold:
            self.ready = self.model_measured = False
            self.started = time.monotonic()
        async with self.owner.connection(count_request=False) as (reader, writer):
            self.process = self.owner.process
            try:
                # The transition is idempotent, including after a child restart.
                await self._command(reader, writer, True)
                self.owner.hosted_voice = True
                link = await asyncio.open_unix_connection(str(self.owner.socket) + '.tts')
            except BaseException:
                await self._stop('ошибка подключения')
                raise
            if cold:
                self.last_load = time.monotonic() - self.started
                self.ready = self.model_measured = True
                diagnostics.field('tts запуск', f'{self.last_load:.3f} с')
            return link

    async def _stop(self, reason='простой'):
        self._cancel_timer()
        self.stopping = True
        owner = self.owner
        try:
            if self.pid and self.process is owner.process and not owner.closing:
                try:
                    reader, writer = await asyncio.open_unix_connection(owner.socket)
                    try:
                        await self._command(reader, writer, False)
                    finally:
                        writer.close()
                    diagnostics.emit(f'GigaEdge · акустическая модель выгружена · {reason}')
                except Exception as exc:
                    # No valid acknowledgement means acoustic residency is unknown.
                    # Retire this SDK only, never restart it to send a detach.
                    diagnostics.emit('GigaEdge · ошибка выгрузки · ' + diagnostics.code(exc))
                    if self.pid and self.process is owner.process and not owner.closing:
                        with contextlib.suppress(ProcessLookupError):
                            self.process.terminate()
        finally:
            self.process = self.started = None
            self.stopping = self.model_measured = self.ready = False
            if self.on_stopped:
                self.on_stopped()


@contextlib.asynccontextmanager
async def prepared_connection(worker, first, frontend, *, giga=False):
    """Cold-start text and acoustic workers in parallel, under the route lease."""
    task = None
    text_request = frontend is not None and first.type == 'synthesize'
    if frontend is not None:
        from frontend_pipeline import prepare
        text = first.data.get('text', '') if text_request else ''
        if not isinstance(text, str):
            raise ValueError('Invalid synthesis text')
        task = asyncio.create_task(prepare(frontend, text, giga=giga) if text.strip() else frontend.warmup())
    try:
        async with worker.connection() as connection:
            if task is not None:
                result = await task
                if text_request and text.strip():
                    first.data = dict(first.data, text=result)
            yield connection
    finally:
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def write_client(event, writer):
    """A failed drain consumes this connection. Never send another error on it."""
    if writer.is_closing():
        raise ClientDisconnected()
    try:
        await async_write_event(event, writer)
    except OSError:
        raise ClientDisconnected() from None
    except (TypeError, RuntimeError):
        # asyncio can clear _write_ready during transport teardown. Keep
        # genuine serialization errors visible while the transport is open.
        if not writer.is_closing():
            raise
        raise ClientDisconnected() from None


async def proxy(worker, first, client_reader, client_writer, frontend=None):
    """One request lease, not one socket lease: idle sockets must not pin models."""
    streaming = first.type in ('synthesize-start', 'transcribe')
    input_stop = 'synthesize-stop' if first.type == 'synthesize-start' else 'audio-stop'
    output_stop = {'synthesize-start': 'synthesize-stopped', 'synthesize': 'audio-stop',
                   'transcribe': 'transcript', 'transcript': 'handled'}[first.type]
    giga = getattr(worker, 'label', '') == 'GigaEdge'
    synthesis = first.type in ('synthesize', 'synthesize-start')
    roll = None
    if giga and synthesis:
        if not hasattr(worker, 'playback'):
            worker.playback = {}
        # The voice id has already been validated by VoiceRouter.
        voice = (first.data.get('voice') or {}).get('name')
        roll = PreRoll(worker.playback.setdefault(voice, History()))
    if synthesis and (giga or frontend is not None):
        from frontend_pipeline import prepare, SentenceBuffer
    trace = diagnostics.current()
    if trace:
        trace.stage = 'подготовка'
        trace.streaming = streaming
        if first.type == 'synthesize' and isinstance(first.data.get('text'), str):
            trace.chars = len(first.data['text'])
            trace.text_ready = time.monotonic()
            if frontend is None:
                trace.prepared(first.data['text'], '', first.data['text'])
        trace.fields['модель'] = 'в памяти' if getattr(worker, 'model_loaded', False) else 'холодный запуск'
    async with prepared_connection(worker, first, frontend, giga=giga) as (reader, writer):
        if trace:
            trace.stage = 'обмен с моделью'
        if trace and first.type == 'synthesize':
            trace.dispatched = time.monotonic()
        await async_write_event(first, writer)

        async def forward_in():
            if not streaming:
                return
            buffer = SentenceBuffer() if synthesis and (frontend is not None or giga) else None
            used_chunks = False
            async def chunk(text, separator=''):
                if text.strip():
                    if trace:
                        trace.text_ready = trace.text_ready or time.monotonic()
                        trace.chars += len(text)
                    if frontend is None:
                        normalized = text
                        if trace:
                            trace.prepared(text, '', text)
                    else:
                        normalized = await prepare(frontend, text, giga=giga)
                    if trace:
                        trace.dispatched = trace.dispatched or time.monotonic()
                    await async_write_event(Event(type='synthesize-chunk', data={'text': normalized + separator}), writer)
            while True:
                try:
                    waiting_text = trace and synthesis and trace.text_ready is None
                    if waiting_text:
                        started = time.monotonic()
                    event = await async_read_event(client_reader)
                    if waiting_text:
                        trace.add('ожидание текста', time.monotonic() - started)
                except (OSError, asyncio.IncompleteReadError):
                    raise ClientDisconnected() from None
                if event is None:
                    raise ClientDisconnected()
                if event.type.startswith('pulsar-'):
                    raise ValueError('Private worker event')
                if trace and trace.kind == 'tts' and event.type in ('synthesize', 'synthesize-chunk'):
                    raw = event.data.get('text', '')
                    if raw:
                        trace.input_at = trace.input_at or time.monotonic()
                        if buffer is None and (event.type == 'synthesize-chunk' or not trace.chars):
                            trace.chars += len(raw)
                            trace.text_ready = trace.text_ready or time.monotonic()
                            trace.prepared(raw, '', raw)
                            trace.dispatched = trace.dispatched or time.monotonic()
                if buffer is not None:
                    if event.type == 'synthesize-chunk':
                        text = event.data.get('text', '')
                        used_chunks = used_chunks or bool(text)
                        for part in buffer.feed(text):
                            await chunk(part, ' ')
                        continue
                    if event.type == 'synthesize':
                        # HA also sends the complete text for old implementations.
                        # Process it only if no real streaming chunks arrived.
                        if not used_chunks:
                            for part in buffer.feed(event.data.get('text', '')):
                                await chunk(part, ' ')
                        continue
                    if event.type == input_stop:
                        await chunk(buffer.finish())
                if trace and trace.kind == 'stt':
                    if event.type == 'audio-chunk':
                        trace.audio += len(event.payload or b'') / 32000
                    elif event.type == 'audio-stop':
                        trace.input_done = time.monotonic()
                        trace.fields['аудио'] = f'{trace.audio:.2f} с'
                await async_write_event(event, writer)
                if event.type == input_stop:
                    return

        async def output(event):
            if trace and trace.kind == 'tts' and event.type == 'audio-chunk' and event.payload:
                rate = (event.data or {}).get('rate')
                if rate in (22050, 24000, 48000):
                    trace.rate = rate
                trace.audio_chunk(event.payload)
            sent = time.monotonic()
            await write_client(event, client_writer)
            if trace:
                trace.write_wait += time.monotonic() - sent

        async def next_event():
            if roll is None or roll.deadline is None:
                return await async_read_event(reader)
            # Do not cancel a partially read Wyoming frame when pre-roll expires.
            pending = asyncio.create_task(async_read_event(reader))
            try:
                done, _ = await asyncio.wait({pending}, timeout=max(0.,roll.deadline-time.monotonic()))
                if not done:
                    for part in roll.release(time.monotonic()):
                        await output(part)
                return await pending
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

        async def forward_out():
            while True:
                event = await next_event()
                if event is None:
                    raise ConnectionError('model worker disconnected')
                if event.data and '_pulsar_stats' in event.data:
                    stats = event.data.pop('_pulsar_stats')
                    if trace:
                        trace.worker_stats(stats)
                if roll and event.type == 'audio-chunk':
                    for part in roll.push(event, time.monotonic()):
                        await output(part)
                    continue
                if roll and event.type == 'audio-stop':
                    for part in roll.release(time.monotonic()):
                        await output(part)
                    roll.finish()
                    if trace:
                        trace.fields['буфер'] = f'{round(1000*roll.waited)} мс'
                        trace.fields['дефицит до буфера'] = f'{round(1000*roll.deficit)} мс'
                await output(event)
                if event.type == 'error':
                    if trace:
                        trace.failure = 'WORKER_ERROR'
                        trace.fields['этап'] = trace.stage
                    worker.failures += 1
                if event.type in (output_stop, 'error') or (first.type == 'transcript' and event.type == 'not-handled'):
                    return

        send = asyncio.create_task(forward_in())
        receive = asyncio.create_task(forward_out())
        try:
            done, _ = await asyncio.wait((send, receive), return_when=asyncio.FIRST_COMPLETED)
            # After the final client input, keep the lease until inference/streaming finishes.
            if send in done:
                await send
            await receive
        finally:
            for task in (send, receive):
                if not task.done():
                    task.cancel()
            await asyncio.gather(send, receive, return_exceptions=True)


class Gateway:
    VOICE_RETRY_DELAY = .15

    def __init__(self, workers, info, conversation_peer=None):
        self.workers = workers
        self.info = info
        self.conversation_peer = conversation_peer
        self.clients = set()
        self.pending_voices = {}
        self.recording = None
        self.voice_session = None
        self.paused = set()
        self.active = dict.fromkeys(('tts', 'stt', 'conversation'), 0)
        self.changed = asyncio.Condition()

    @contextlib.asynccontextmanager
    async def request(self, name):
        async with self.changed:
            await self.changed.wait_for(lambda: name not in self.paused)
            self.active[name] += 1
        try:
            with diagnostics.request(name) as trace:
                if name == 'stt':
                    # A second transcribe invalidates both hints, even if it
                    # finishes before the first lookup returns from HA.
                    self.recording = trace if self.active[name] == 1 else None
                yield
        finally:
            if name == 'stt':
                self.recording = None
            async with self.changed:
                self.active[name] -= 1
                self.changed.notify_all()

    @contextlib.asynccontextmanager
    async def drain(self, names):
        # The settings controller serializes changes. Never wait for idle sockets.
        try:
            async with self.changed:
                self.paused.update(names)
                async with asyncio.timeout(120):
                    await self.changed.wait_for(lambda: not any(self.active[n] for n in names))
            yield
        finally:
            async with self.changed:
                self.paused.difference_update(names)
                self.changed.notify_all()

    def hint_voice(self, voice=None, *, intent=None):
        """None requests an STT lookup. Hints never choose the voice for a request."""
        router = self.workers.get('tts')
        session = self.voice_session
        if not isinstance(router, VoiceRouter):
            return
        is_stt = voice is None and intent is None
        stage = 'запись' if is_stt else 'диалог'
        if session is None or self.paused:
            _voice_log(stage, 'нет соединения с Assist' if session is None else 'смена настроек')
            return
        recording = self.recording if is_stt else None
        if is_stt and recording is None:
            _voice_log(stage, 'нет записи или одновременно идут несколько')
            return
        if not router.preparing and all(w.model_loaded or w.active for w in router.workers.values()):
            return
        key = recording if is_stt else ('intent' if intent is not None else voice)
        if key in self.pending_voices:
            return

        def current():
            if self.paused or self.workers.get('tts') is not router or self.voice_session is not session:
                _voice_log(stage, 'смена службы или настроек')
                return False
            if is_stt and (self.recording is not recording or recording.input_done is not None):
                _voice_log(stage, 'запись завершена или пересеклась с другой')
                return False
            return True

        async def lookup():
            result = await asyncio.to_thread(session.lookup_voice, intent)
            if not current():
                return None
            if is_stt and result.retry:
                _voice_log(stage, result.reason + ' · повтор поиска')
                await asyncio.sleep(self.VOICE_RETRY_DELAY)
                if not current():
                    return None
                result = await asyncio.to_thread(session.lookup_voice)
                if not current():
                    return None
            if not result.voice:
                _voice_log(stage, 'пропуск · ' + result.reason)
            return result.voice

        async def run():
            async with self.changed:
                if not current():
                    return
                self.active['tts'] += 1
            try:
                selected = voice if voice is not None else await lookup()
                if selected:
                    stt = self.workers.get('stt') if is_stt else None
                    await router.prefetch(selected, recording=stt)
            except Exception as exc:
                diagnostics.emit(f'TTS · {stage} · ранняя загрузка пропущена · ' + diagnostics.code(exc))
            finally:
                async with self.changed:
                    self.active['tts'] -= 1
                    self.changed.notify_all()

        # Leave no transcript or client logging context in a background task.
        with diagnostics.bind(None):
            task = asyncio.create_task(run())
        self.pending_voices[key] = task
        task.add_done_callback(lambda _: self.pending_voices.pop(key, None))

    def authorized(self, writer):
        from ha_assist import peer_allowed
        return peer_allowed(writer.get_extra_info("peername"), self.conversation_peer)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            while (event := await async_read_event(reader)) is not None:
                if event.type == 'describe':
                    if not self.authorized(writer):
                        info = Info.from_event(self.info)
                        info.handle = []
                        await write_client(info.event(), writer)
                    else:
                        await write_client(self.info, writer)
                    continue
                if event.type in ('synthesize', 'synthesize-start'):
                    name = 'tts'
                elif event.type == 'transcribe':
                    name = 'stt'
                elif event.type == 'transcript':
                    name = 'conversation'
                else:
                    await write_client(error('unsupported_event'), writer)
                    return
                async with self.request(name):
                    if name == "conversation" and not self.authorized(writer):
                        diagnostics.current().failure = 'CONVERSATION_FORBIDDEN'
                        await write_client(error("conversation_forbidden"), writer)
                        continue
                    worker = self.workers.get(name)
                    if worker is None:
                        diagnostics.current().failure = 'DISABLED'
                        await write_client(error(name + '_disabled'), writer)
                        continue
                    if name == 'stt' and self.voice_session is not None and self.authorized(writer):
                        self.hint_voice()
                    selected = worker
                    try:
                        if name == 'conversation' and hasattr(worker, 'ask'):
                            from conversation import respond
                            await write_client(await respond(worker, event), writer)
                        elif isinstance(worker, VoiceRouter):
                            try:
                                label = worker.select(event)
                            except ValueError:
                                diagnostics.current().failure = 'VOICE_NOT_FOUND'
                                await write_client(error('voice_not_found'), writer)
                                if event.type == 'synthesize-start':
                                    return
                                continue
                            # Make the default explicit as the shared VITS worker
                            # cannot infer which of its two speakers was selected.
                            event.data = dict(event.data)
                            event.data['voice'] = dict(event.data.get('voice') or {}, name=VOICES[label][0])
                            diagnostics.field('голос', label)
                            start = time.monotonic()
                            async with worker.route(label) as selected:
                                diagnostics.current().add('очередь', time.monotonic()-start)
                                await proxy(selected, event, reader, writer, worker.text_for(worker.family))
                        else:
                            await proxy(worker, event, reader, writer)
                    except ClientDisconnected:
                        diagnostics.current().failure = 'CLIENT_DISCONNECTED'
                        return
                    except (OSError, ValueError, RuntimeError, TimeoutError, asyncio.IncompleteReadError) as exc:
                        diagnostics.failure(exc)
                        process = getattr(selected, 'process', None)
                        diagnostics.process_exit(getattr(process, 'returncode', None))
                        if not isinstance(exc, StartupReported):
                            LOG.error('%s worker: %s', name, type(exc).__name__)
                        await write_client(error(name + '_failed'), writer)
                        return
        except (ClientDisconnected, ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            self.clients.discard(task)

    async def close(self):
        self.voice_session = None
        for task in self.clients.copy():
            task.cancel()
        await asyncio.gather(*self.clients, return_exceptions=True)
        hints = list(self.pending_voices.values())
        for task in hints:
            task.cancel()
        await asyncio.gather(*hints, return_exceptions=True)
        await asyncio.gather(*(worker.close() for worker in self.workers.values()))
