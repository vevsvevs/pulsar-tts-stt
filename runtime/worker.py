"""One independently unloadable local model process; no public listening port."""

import asyncio
import contextlib
import os
import signal
import sys
import time
import diagnostics
from contextlib import asynccontextmanager
from pathlib import Path
from model_ready import ready_path


class ClientDisconnected(EOFError):
    """The public Wyoming peer left. The model lease still needs cleanup."""


class StartupReported(RuntimeError):
    """A child already emitted a safe diagnostic before exiting."""
    exit_code = 78


class Worker:
    # Let short bursts reuse buffers; reclaim freed heap pages only in a
    # quiet interval, independently of the model's unload setting.
    # An unconfirmed Assist hint must not pin an unused voice indefinitely.
    PREFETCH_TTL = 30
    TRIM_DELAY = 5
    TRIM_INTERVAL = 30

    def __init__(self, name, label, directory, idle, args=(), startup_timeout=180, socket_id=None, supervisor_token=None, ha_env=None):
        self.name = name
        self.label = label
        self.socket = Path(directory) / ((socket_id or name) + '.sock')
        self.idle = idle
        self.args = tuple(args)
        self.startup_timeout = startup_timeout
        self.supervisor_token = supervisor_token
        self.ha_env = dict(ha_env or {}) if name == "conversation" else {}
        self.process = None
        self.lock = asyncio.Lock()
        # All leases prevent unloading. Only public ones count as requests.
        self.active = 0
        self.background = 0
        self.timer = None
        self.trim_timer = None
        self.last_trim = None
        self.deadline = None
        self.idle_since = None
        self.started = None
        self.connected_at = None
        self.last_load = None
        self.model_measured = False
        self.prefetched = False
        self.requests = 0
        self.failures = 0
        self.ready = False
        # A retained process still owns its socket and memory but no model.
        self.keep_process = False
        self.suspended = False
        self.closing = False
        self.stopping = False
        self.on_stopped = None

    @property
    def pid(self):
        proc = self.process
        return proc.pid if proc is not None and proc.returncode is None else None

    def _cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
        self.timer = self.deadline = None
        if self.trim_timer is not None:
            self.trim_timer.cancel()
            self.trim_timer = None

    def set_idle(self, seconds):
        if seconds == self.idle:
            return
        self.idle = seconds
        self._schedule(preserve=True)

    async def set_retention(self, enabled):
        if self.keep_process == enabled:
            return
        async with self.lock:
            self.keep_process = enabled
            if self.suspended and not enabled:
                await self._stop('изменение настроек')

    @property
    def resident(self):
        return bool(self.pid) and not self.suspended

    @property
    def used_by_client(self):
        """Only public leases count. Startup and unconfirmed Assist hints do not."""
        return self.requests > 0

    @property
    def model_loaded(self):
        # A lazy worker may have accepted an empty stream without loading
        # weights. A process awaiting termination also cannot serve a preload.
        return self.resident and self.model_measured and not self.stopping

    def _schedule(self, preserve=False):
        self._cancel_timer()
        if self.closing or self.stopping or self.active or not self.resident:
            return
        loop = asyncio.get_running_loop()
        if not preserve or self.idle_since is None:
            self.idle_since = loop.time()
        ttl = min(self.PREFETCH_TTL, self.idle or self.PREFETCH_TTL) if self.prefetched else self.idle
        if ttl:
            self.deadline = self.idle_since + ttl
            self.timer = loop.call_at(self.deadline, self._expired)
        # Measured heap retention is in Alisa and GigaAM, not in the native
        # GigaEdge bridges. Leave native workers' request loops untouched.
        if self.ready and (self.name == 'stt' or
                           (self.name == 'tts' and self.args[:1] != ('GigaEdge',))):
            delay = self.TRIM_DELAY
            if self.last_trim is not None:
                delay = max(delay, self.TRIM_INTERVAL - (loop.time() - self.last_trim))
            if not self.idle or delay < self.idle:
                self.trim_timer = loop.call_later(delay, self._trim_if_idle, self.process)

    def _trim_if_idle(self, process):
        self.trim_timer = None
        if (self.active or not self.ready or self.stopping or self.closing or
                self.process is not process or not self.pid):
            return
        with contextlib.suppress(ProcessLookupError):
            process.send_signal(signal.SIGUSR1)
            self.last_trim = asyncio.get_running_loop().time()

    def _expired(self):
        self.timer = self.deadline = None
        asyncio.create_task(self._unload_if_idle())

    async def _unload_if_idle(self):
        async with self.lock:
            # A real request can confirm a speculative voice (or settings
            # can disable idle unloading) after expiry but before this task.
            if not self.active and self.timer is None and (self.idle or self.prefetched):
                await self._release_models()

    async def _model_command(self, resume):
        """One private command per connection. Never send it over a client stream."""
        reader, writer = await asyncio.open_unix_connection(self.socket)
        try:
            if self.name == 'frontend':
                from frontend_pipeline import RESUME, SUSPEND, U32
                writer.write(U32.pack(RESUME if resume else SUSPEND))
                await writer.drain()
                if U32.unpack(await reader.readexactly(U32.size))[0] != 0:
                    raise RuntimeError('Text model transition failed')
            else:
                from wyoming.event import Event, async_read_event, async_write_event
                op = 'pulsar-resume' if resume else 'pulsar-unload'
                expected = 'pulsar-ready' if resume else 'pulsar-unloaded'
                await async_write_event(Event(type=op), writer)
                reply = await async_read_event(reader)
                if not reply or reply.type != expected:
                    raise RuntimeError('Speech model transition failed')
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _release_models(self, reason='простой'):
        """Only for an idle lease. The caller holds self.lock across the ACK."""
        if not self.keep_process or not self.used_by_client or self.closing or not self.pid:
            await self._stop(reason)
            return
        if self.suspended:
            return
        self._capture_model_ready()
        self._cancel_timer()
        self.stopping = True
        try:
            async with asyncio.timeout(30):
                await self._model_command(False)
            ready_path(self.socket).unlink(missing_ok=True)
        except asyncio.CancelledError:
            await self._stop('отмена выгрузки')
            raise
        except Exception as exc:
            # A broken channel must never advertise a healthy, reusable process.
            diagnostics.emit(f'{self.name} · ошибка выгрузки весов · {diagnostics.code(exc)}')
            await self._stop('сбой выгрузки')
            return
        finally:
            self.stopping = False
        self.suspended = True
        self.ready = self.model_measured = self.prefetched = False
        self.started = self.connected_at = self.last_trim = None
        if self.on_stopped is not None:
            self.on_stopped()
        print(f'{self.name} · модель выгружена из памяти · процесс сохранён', flush=True)

    async def _resume_models(self):
        # STT and Alisa load on the next audio/text event or private preload.
        self.started = time.monotonic()
        self.suspended = False
        if self.lazy_model:
            return
        try:
            async with asyncio.timeout(self.startup_timeout):
                await self._model_command(True)
        except asyncio.CancelledError:
            await self._stop('отмена загрузки')
            raise
        except Exception as exc:
            # No client payload has been sent yet. Reopen in a fresh worker.
            diagnostics.emit(f'{self.name} · ошибка повторной загрузки · {diagnostics.code(exc)}')
            await self._stop('сбой повторной загрузки')

    @property
    def lazy_model(self):
        return self.name == "stt" or (self.name == "tts" and self.args[:1] != ("GigaEdge",))

    def _capture_model_ready(self):
        if not self.lazy_model or self.model_measured or not self.started or not self.process:
            return
        try:
            pid, start, ready = ready_path(self.socket).read_text(encoding="ascii").split()
            start, ready = float(start), float(ready)
            if int(pid) != self.process.pid or not self.started <= start <= ready <= time.monotonic():
                return
        except (OSError, ValueError):
            return
        # Lazy workers may sit on an open socket waiting for audio or text.
        # This is a process event, even when the monitor reads the marker first.
        self.last_load = ready - start
        self.model_measured = True
        if diagnostics.DETAIL:
            lines = []
            if self.connected_at is not None:
                lines.append('От подключения до начала загрузки  ' +
                             diagnostics.ms(max(0., start - self.connected_at)))
            lines.append('Загрузка модели  ' + diagnostics.ms(self.last_load))
            diagnostics.block('STT' if self.name == 'stt' else 'Alisa', lines)

    async def _stop(self, reason='простой'):
        self._capture_model_ready()
        self._cancel_timer()
        self.last_trim = None
        self.ready = False
        proc = self.process
        self.stopping = True
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 4)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            cause = 'остановка' if self.closing else reason
            print(f'{self.name} · модель выгружена из памяти · {cause} · exit={proc.returncode}', flush=True)
        self.process = None
        self.suspended = False
        self.stopping = False
        self.socket.unlink(missing_ok=True)
        ready_path(self.socket).unlink(missing_ok=True)
        self.model_measured = False
        self.started = self.connected_at = None
        if proc is not None and self.on_stopped is not None:
            self.on_stopped()

    async def _connect(self):
        if self.closing:
            raise RuntimeError('Worker is shutting down')
        if self.suspended and self.pid:
            await self._resume_models()
        if not self.pid:
            if self.process is not None and self.process.returncode is not None:
                diagnostics.process_exit(self.process.returncode)
                diagnostics.emit(f'{self.name} · процесс завершился · exit={self.process.returncode} · повторный запуск')
            await self._stop()
            env = dict(os.environ)
            for key in ('SUPERVISOR_TOKEN', 'PULSAR_HA_URL', 'PULSAR_HA_TOKEN'):
                env.pop(key, None)
            if self.name == 'conversation':
                if self.supervisor_token:
                    env['SUPERVISOR_TOKEN'] = self.supervisor_token
                env.update(self.ha_env)
            self.started = time.monotonic()
            if self.name in ('frontend', 'tts'):
                env['PULSAR_SPEECH_STARTED'] = str(self.started)
                voice = getattr(self, 'users', {}).get('GigaEdge')
                env['PULSAR_VOICE_FIRST'] = '1' if voice and voice.active else '0'
            self.process = await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'component_worker', self.name, str(self.socket),
                *self.args, env=env,
            )
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if not self.pid:
                diagnostics.process_exit(self.process.returncode)
                reports_startup = self.name == 'conversation' or (
                    self.name == 'tts' and self.args[:1] == ('GigaEdge',))
                if reports_startup and self.process.returncode == StartupReported.exit_code:
                    raise StartupReported()
                raise RuntimeError(f'{self.name}: worker exited ({self.process.returncode})')
            try:
                reader, writer = await asyncio.open_unix_connection(self.socket)
            except (FileNotFoundError, ConnectionRefusedError):
                await asyncio.sleep(.05)
                continue
            if not self.ready:
                self.connected_at = time.monotonic()
                startup = self.connected_at - self.started
                diagnostics.field(self.name + ' запуск', f'{startup:.3f} с')
                if not self.lazy_model:
                    self.last_load = startup
                    self.model_measured = True
                self.ready = True
                if self.name == 'frontend':
                    print('SHARED_FRONTEND_READY', flush=True)
            self._capture_model_ready()
            return reader, writer
        await self._stop('истекло время запуска')
        raise TimeoutError(f'{self.name}: worker startup timeout')

    def _release(self, count_request):
        if not count_request:
            self.background -= 1
        self.active -= 1
        self._schedule()

    @asynccontextmanager
    async def connection(self, *, count_request=True, prefetch=False):
        writer = None
        queued = time.monotonic()
        async with self.lock:
            trace = diagnostics.current()
            if trace:
                trace.add(self.name + ' очередь', time.monotonic() - queued)
            self._cancel_timer()
            self.active += 1
            if count_request:
                self.prefetched = False
                self.requests += 1
            else:
                self.background += 1
                if prefetch and not self.model_loaded:
                    self.prefetched = True
            try:
                with diagnostics.phase(self.name + ' подключение', self.startup_timeout):
                    reader, writer = await self._connect()
            except BaseException:
                if count_request:
                    self.failures += 1
                self._release(count_request)
                raise
        try:
            yield reader, writer
        except ClientDisconnected:
            raise
        except Exception:
            if count_request:
                self.failures += 1
            raise
        finally:
            try:
                if writer:
                    writer.close()
                    with contextlib.suppress(OSError):
                        await writer.wait_closed()
            finally:
                async with self.lock:
                    self._capture_model_ready()
                    self._release(count_request)

    async def preload_stt(self):
        await self.preload_model()

    async def preload_model(self):
        """Load a recognizer or voice through the private protocol, without speech."""
        if not self.lazy_model:
            return await self.warmup()
        from wyoming.event import Event, async_read_event, async_write_event
        self._capture_model_ready()
        if self.model_loaded:
            return
        async with self.connection(count_request=False) as (reader, writer):
            async with asyncio.timeout(self.startup_timeout):
                await async_write_event(Event(type='pulsar-preload'), writer)
                event = await async_read_event(reader)
                if event is None or event.type != 'pulsar-ready':
                    raise RuntimeError(f'{self.name} preload failed')
            self._capture_model_ready()

    async def finish_startup(self):
        """Only a real synthesis earns a voice permanent residency at zero idle."""
        async with self.lock:
            if self.active or self.requests or self.closing or not self.resident:
                return
            if self.prefetched:
                # An Assist hint still has its short TTL, even with no idle timer.
                self._schedule()
                return
            if self.name == 'tts' or self.idle:
                await self._release_models('завершён начальный прогрев')

    async def warmup(self):
        """Start the worker without treating its readiness probe as a request."""
        if self.ready and self.resident and not self.stopping:
            return
        async with self.connection(count_request=False):
            pass

    async def unload(self):
        """Unload a reusable worker without forgetting counters or its socket."""
        async with self.lock:
            if self.active:
                raise RuntimeError('Cannot unload an active model')
            self._cancel_timer()
            await self._stop('выгрузка по запросу')

    async def close(self):
        self.closing = True
        self._cancel_timer()
        async with self.lock:
            await self._stop()

    def status(self):
        self._capture_model_ready()
        pid = self.pid
        active = self.active - self.background
        if not pid or self.suspended:
            state = 'unloaded' if not self.active else 'loading'
        elif self.stopping:
            state = 'unloading'
        elif not self.ready or (self.background and not self.model_measured):
            state = 'loading'
        else:
            state = 'active' if active else 'idle'
        return dict(name=self.name, label=self.label, state=state, pid=pid,
                    active=active, requests=self.requests, failures=self.failures,
                    idle_seconds=self.idle,
                    unload_in=max(0, round(self.deadline - time.monotonic())) if self.deadline else None,
                    startup_seconds=round(self.last_load, 2) if self.last_load is not None else None)
