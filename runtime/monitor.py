"""Same monitor plus authenticated application settings, one HTTP listener."""

import asyncio
import contextlib
import http.client
import json
import re
import os
import time
from pathlib import Path

import ha_discovery
import memory

START = time.monotonic()
HTML = Path(__file__).with_name('monitor.html')
SETTINGS_HTML = Path(__file__).with_name('settings.html')
FRONTENDS = ('frontend', 'frontend_gigaedge')


def _weight_source(worker, row, *, separate_text=False):
    """Describe the configured model without doing any filesystem I/O."""
    name = row['name']
    exclude = None
    suffixes = ('.onnx', '.onnx.data', '.gguf')
    if name == 'tts':
        if row.get('model_family') == 'GigaEdge':
            root = Path('/opt/gigaedge/tts/model')
            # GigaEdge text includes homographs.data as an external tensor.
            suffixes = ('.onnx', '.data', '.npy')
            if separate_text:
                # Only standalone GigaEdge includes its own text weights.
                exclude = root / 'text'
        else:
            root = Path('/voice')
    elif name == 'stt' and len(getattr(worker, 'args', ())) >= 2:
        root = Path(worker.args[1])
    elif name == 'conversation' and getattr(worker, 'args', ()):
        root = Path(worker.args[0]) / 'model'
    elif name in FRONTENDS:
        profile = getattr(worker, 'profile', 'gigaedge')
        root = {'silero': Path('/opt/stress'), 'gigaedge': Path('/opt/gigaedge/tts/model/text')}.get(
            profile, Path('/opt/ruaccent/small'))
        suffixes = ('.onnx', '.data', '.npy')
    else:
        return None
    return root, suffixes, exclude


def weights_bytes(source):
    """Actual bytes of weights and external tensors, read on the sampling thread."""
    if source is None:
        return None
    root, suffixes, exclude = source
    try:
        sizes = [p.stat().st_size for p in root.rglob('*') if p.name.endswith(suffixes)
                 and (exclude is None or exclude not in p.parents) and p.is_file()]
        return sum(sizes) if sizes else None
    except OSError:
        return None


def _capture(workers):
    """Worker state belongs to the event loop. Only immutable keys go to the thread."""
    components, entries, sources = [], [], []
    # Keep one row per physical text worker, even when both families use it.
    frontends = {name: dict(workers[name].status(), name=name)
                 for name in FRONTENDS if workers.get(name) is not None}
    profiles = {family: row['profile'] for row in frontends.values() for family in row['families']}
    for name in ('tts', *FRONTENDS, 'stt', 'conversation'):
        worker = workers.get(name)
        if worker is None:
            if name not in FRONTENDS:
                components.append(dict(name=name, state='disabled', pid=None,
                                       **memory.process(None), process_count=0, weights_bytes=None))
            continue
        row = frontends[name] if name in frontends else dict(worker.status())
        if 'models' in row:
            row['models'] = [dict(m) for m in row['models']]
        for entry in row.get('models', [row]):
            entries.append(entry)
            family = entry.get('model_family')
            if name == 'tts' and family:
                entry['frontend_profile'] = profiles.get(family, 'gigaedge')
            source = _weight_source(worker, entry, separate_text=family in profiles)
            # A weight release or reload can change PSS without changing the PID.
            sources.append((entry['pid'], source, entry.get('state') == 'unloaded'))
        components.append(row)
    return components, entries, tuple(sources)


def _measure(sources, weight_cache):
    index = memory.process_index()
    sizes, processes = {}, {}
    readings = []
    for pid, source, _unloaded in sources:
        if pid not in processes:
            processes[pid] = memory.tree(pid, index)
        # Image contents are fixed. STT installs switch directory atomically.
        # Discard removed profiles and retry missing files on the next sample.
        key = None
        if source is not None:
            try:
                st = source[0].stat()
                key = source, st.st_dev, st.st_ino, st.st_mtime_ns
            except OSError:
                pass
        size = weight_cache.get(key)
        if size is None:
            size = weights_bytes(source)
        if key is not None and size is not None:
            sizes[key] = size
        readings.append(dict(processes[pid], weights_bytes=size))
    return readings, memory.process(os.getpid()), memory.container(), sizes


def _total(rows, field):
    values = [row.get(field) for row in rows]
    return sum(values) if all(v is not None for v in values) else None


def _voice_cards(models, frontend):
    """Preserve raw process metrics for API clients, fold text into voice cards."""
    voices = {m['model_family']: m for m in models if m['model_family'] in frontend['families']}
    for model in voices.values():
        # Disk size per voice includes every file needed by this voice, even when idle.
        model['display'] = {'weights_bytes': _total((model, frontend), 'weights_bytes')}
    if not frontend['pid'] or not voices:
        return
    live = {k: m for k, m in voices.items() if k in frontend.get('consumers', ())
            or (m['pid'] and m.get('state') != 'unloaded')}
    owner = next((m for m in voices.values() if m['pid'] == frontend['pid']), None)
    if owner is not None:
        # Only the attached SDK has one process tree for text and synthesis.
        frontend.update(dict.fromkeys(memory.PROCESS_FIELDS))
        frontend.update(memory_accounted_in=owner['model_family'], process_count=0)
    else:
        # An external processor outlives either voice. Prefer a live consumer
        # over a suspended process and retain the footprint even during detach.
        candidates = live or {k: m for k, m in voices.items() if m['pid']} or voices
        if frontend.get('retained_gigaedge') and 'GigaEdge' in voices:
            owner = voices['GigaEdge']
        else:
            owner = candidates.get('GigaEdge') or candidates['Alisa']
        display = owner['display']
        for field in (*memory.PROCESS_FIELDS, 'process_count'):
            display[field] = _total((owner, frontend), field)
        if (not owner['pid'] or owner.get('state') == 'unloaded') and frontend.get('state') != 'unloaded':
            display['frontend_only'] = True
    for model in live.values():
        if model is not owner:
            model['display']['frontend_accounted_in'] = owner['model_family']


def _assemble(components, entries, readings, gateway, container):
    for entry, metrics in zip(entries, readings):
        entry.update(metrics)
    tts = components[0]
    models = tts.get('models', [])
    if models:
        for field in (*memory.PROCESS_FIELDS, 'process_count'):
            tts[field] = _total(models, field)
        sizes = [m['weights_bytes'] for m in models if m['weights_bytes'] is not None]
        tts['weights_bytes'] = sum(sizes) if sizes else None
        for row in components:
            if row['name'] in FRONTENDS:
                _voice_cards(models, row)
    # The TTS row already aggregates both worker trees. Never sum them again.
    counted = [row for row in components if not row.get('memory_accounted_in')]
    engines = {field: sum(row[field] for row in counted)
               if all(row[field] is not None for row in counted) else None
               for field in ('pss_bytes', 'rss_bytes')}
    model_rows = [row for row in components if row['name'] not in FRONTENDS]
    model_engines = {field: sum(row[field] for row in model_rows)
                     if all(row[field] is not None for row in model_rows) else None
                     for field in ('pss_bytes', 'rss_bytes')}
    return dict(timestamp=int(time.time()), uptime_seconds=round(time.monotonic() - START),
                container=container, gateway=gateway, engines=engines,
                model_engines=model_engines,
                components=components)


def snapshot(workers):
    components, entries, sources = _capture(workers)
    return _assemble(components, entries, *_measure(sources, {})[:3])


class StatusSampler:
    """One demand-driven /proc sample per second for all monitor clients."""
    def __init__(self, workers):
        self.workers = workers
        self.sources = self.task = None
        self.weights = {}
        self.until = 0

    async def get(self):
        while True:
            components, entries, sources = _capture(self.workers)
            if self.sources == sources and time.monotonic() < self.until:
                return _assemble(components, entries, *self.metrics)
            if self.task is None:
                self.task = asyncio.create_task(self._sample(sources))
            # A client timeout must not cancel another client's measurement.
            await asyncio.shield(self.task)
            # Recapture timers, requests and PIDs after disk I/O. A changed PID
            # or profile must never inherit the previous process's memory.

    async def _sample(self, sources):
        try:
            readings, gateway, container, self.weights = await asyncio.to_thread(
                _measure, sources, self.weights)
            self.metrics = readings, gateway, container
            self.sources = sources
            self.until = time.monotonic() + 1
        finally:
            self.task = None


async def respond(writer, status, content_type, body, allow=None):
    headers = (f'HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n'
               'Cache-Control: no-store\r\nConnection: close\r\nX-Content-Type-Options: nosniff\r\n'
               "Content-Security-Policy: default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'\r\n")
    if allow is not None:
        headers += f'Allow: {allow}\r\n'
    writer.write((headers + '\r\n').encode('ascii') + body)
    await writer.drain()


class AppLink:
    """Resolve the installed repository-prefixed slug only on Ingress page requests."""
    def __init__(self, token):
        self.token = token
        self.href = None
        self.lock = asyncio.Lock()

    async def render(self, page):
        if not self.token:
            return page
        async with self.lock:
            if self.href is None:
                try:
                    info = await asyncio.wait_for(asyncio.to_thread(
                        ha_discovery.request, self.token, 'GET', '/addons/self/info'), 1.5)
                    slug = info['data']['slug']
                    if not isinstance(slug, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', slug):
                        return page
                    self.href = f'href="/config/app/{slug}/info"'.encode('ascii')
                except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                    # An unavailable Supervisor must not break the UI. Retry next page.
                    return page
        return page.replace(b'data-ha-back hidden', self.href, 1)


async def serve(workers, host='0.0.0.0', port=8099, ingress_only=False, control=None):
    sampler = StatusSampler(workers)
    link = AppLink(control.runtime.token if ingress_only and control is not None else None)
    pages = {'/': HTML, '/monitor': HTML}
    if control is not None:
        pages['/settings'] = SETTINGS_HTML

    async def handle(reader, writer):
        try:
            peer = writer.get_extra_info('peername')
            if ingress_only and (not peer or peer[0] != '172.30.32.2'):
                await respond(writer, '403 Forbidden', 'text/plain', b'Ingress only')
                return
            async with asyncio.timeout(5):
                line = await reader.readline()
                if len(line) > 1024:
                    return
                method, path, version = line.decode('ascii').strip().split()
                if version not in ('HTTP/1.0', 'HTTP/1.1'):
                    return
                headers = {}
                size = 0
                while (line := await reader.readline()) not in (b'\r\n', b'\n', b''):
                    size += len(line)
                    if size > 8192: return
                    key, val = line.decode('latin1').split(':', 1)
                    key = key.strip().lower()
                    if key in headers: return
                    headers[key] = val.strip()
                if 'transfer-encoding' in headers: return
                async def reply(status, obj, allow=None):
                    await respond(writer, status, 'application/json; charset=utf-8',
                                  json.dumps(obj, ensure_ascii=False).encode(), allow=allow)
                if method == 'GET' and path in pages:
                    await respond(writer, '200 OK', 'text/html; charset=utf-8', await link.render(pages[path].read_bytes()))
                elif method == 'GET' and path == '/api/status':
                    await reply('200 OK', await sampler.get())
                elif path in pages or path == '/api/status':
                    await reply('405 Method Not Allowed', {'error': 'Метод не поддерживается'}, allow='GET')
                elif path in ('/api/settings', '/api/settings/progress', '/api/settings/areas') and control is not None:
                    if not control.allowed(headers):
                        await reply('401 Unauthorized', {'error': 'Требуется ключ администратора'})
                        return
                    if path == '/api/settings/progress':
                        if method == 'GET':
                            await reply('200 OK', control.result)
                        else:
                            await reply('405 Method Not Allowed', {'error': 'Метод не поддерживается'}, allow='GET')
                    elif path == '/api/settings/areas' and method != 'POST':
                        await reply('405 Method Not Allowed', {'error': 'Метод не поддерживается'}, allow='POST')
                    elif method == 'GET':
                        await reply('200 OK', control.view())
                    elif method == 'POST':
                        import settings
                        if headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
                            await reply('415 Unsupported Media Type', {'error': 'Некорректный формат'})
                            return
                        try:
                            n = int(headers.get('content-length', ''))
                            if not 0 < n <= 1024 * 1024: raise ValueError()
                            body = json.loads(await reader.readexactly(n))
                            if path == '/api/settings/areas':
                                result = await control.areas(body, headers)
                                await reply('200 OK', result)
                                return
                            result = control.submit(body, headers)
                        except PermissionError:
                            await reply('403 Forbidden', {'error': 'Обновите страницу и повторите'})
                            return
                        except settings.SettingsError as exc:
                            await reply('400 Bad Request', {'error': str(exc)})
                            return
                        except (ValueError, UnicodeError, asyncio.IncompleteReadError):
                            await reply('400 Bad Request', {'error': 'Некорректный JSON'})
                            return
                        except OSError:
                            await reply('503 Service Unavailable', {'error': 'Не удалось сохранить настройки'})
                            return
                        await reply('200 OK' if result['state'] == 'unchanged' else '202 Accepted', result)
                    else:
                        await reply('405 Method Not Allowed', {'error': 'Метод не поддерживается'}, allow='GET, POST')
                else:
                    await respond(writer, '404 Not Found', 'text/plain', b'Not Found')
        except (TimeoutError, OSError, UnicodeError, ValueError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
    server = await asyncio.start_server(handle, host, port, limit=16384)
    print('Pulsar TTS/STT · веб-интерфейс включён (порт 8099)', flush=True)
    return server
