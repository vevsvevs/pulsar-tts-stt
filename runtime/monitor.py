"""Same monitor plus authenticated application settings, one HTTP listener."""

import asyncio
import contextlib
import json
import os
import time
from pathlib import Path

import memory

START = time.monotonic()
HTML = Path(__file__).with_name('monitor.html')
SETTINGS_HTML = Path(__file__).with_name('settings.html')


def weights_bytes(worker, row):
    """Actual bytes of main model files present on disk, not a RAM estimate."""
    name = row['name']
    exclude = None
    if name == 'tts':
        if row.get('model_family') == 'GigaEdge':
            root = Path('/opt/gigaedge/tts/model')
            if getattr(getattr(worker, 'frontend', None), 'profile', None) == 'gigaedge':
                # Text weights are already shown in their own card.
                exclude = root / 'text'
        else:
            root = Path('/voice')
    elif name == 'stt' and len(getattr(worker, 'args', ())) >= 2:
        root = Path(worker.args[1])
    elif name == 'conversation' and getattr(worker, 'args', ()):
        root = Path(worker.args[0]) / 'model'
    elif name == 'frontend':
        # Text ONNX files, external tensors and Silero's embeddings on disk.
        try:
            profile = getattr(worker, 'profile', 'gigaedge')
            root = {'silero': Path('/opt/stress'), 'gigaedge': Path('/opt/gigaedge/tts/model/text')}.get(
                profile, Path('/opt/ruaccent/small'))
            paths = [p
                     for p in root.rglob('*') if p.is_file()
                     and p.name.endswith(('.onnx', '.data', '.npy'))]
            return sum(p.stat().st_size for p in paths) if paths else None
        except OSError:
            return None
    else:
        return None
    try:
        # GigaEdge includes separate .onnx.data tensors; use only model files.
        paths = [p for p in root.rglob('*') if p.name.endswith(('.onnx', '.onnx.data', '.gguf'))
                 and (exclude is None or exclude not in p.parents) and p.is_file()]
        return sum(p.stat().st_size for p in paths) if paths else None
    except OSError:
        return None


def snapshot(workers):
    components = []
    giga_pid = None
    index = memory.process_index()
    for name in ('tts',) + (('frontend',) if 'frontend' in workers else ()) + ('stt', 'conversation'):
        worker = workers.get(name)
        if worker is None:
            components.append(dict(name=name, state='disabled', pid=None,
                                   **memory.process(None), process_count=0, weights_bytes=None))
            continue
        row = worker.status()
        if name == 'tts' and 'models' in row:
            for model in row['models']:
                if model.get('model_family') == 'GigaEdge':
                    giga_pid = model['pid']
                model.update(memory.tree(model['pid'], index))
                model['weights_bytes'] = weights_bytes(worker, model)
            # PSS adds across process trees without double-counting shared
            # pages. If any PSS is unavailable expose RSS as fallback.
            for field in (*memory.PROCESS_FIELDS, 'process_count'):
                values = [m.get(field) for m in row['models']]
                row[field] = sum(values) if all(v is not None for v in values) else None
            sizes = [m['weights_bytes'] for m in row['models'] if m['weights_bytes'] is not None]
            row['weights_bytes'] = sum(sizes) if sizes else None
        else:
            if name == 'frontend' and row.get('shared') and giga_pid is not None and row['pid'] == giga_pid:
                # The SDK process also owns the acoustic model. Its total is
                # already reported in GigaEdge. Per-model PSS is unavailable.
                row.update(dict.fromkeys(memory.PROCESS_FIELDS))
                row.update(memory_accounted_in='GigaEdge', process_count=0)
            else:
                row.update(memory.tree(row['pid'], index))
            row['weights_bytes'] = weights_bytes(worker, row)
        components.append(row)
    gateway = memory.process(os.getpid())
    # The TTS row already aggregates both worker trees. Never sum them again.
    counted = [row for row in components if not row.get('memory_accounted_in')]
    engines = {field: sum(row[field] for row in counted)
               if all(row[field] is not None for row in counted) else None
               for field in ('pss_bytes', 'rss_bytes')}
    model_rows = [row for row in components if row['name'] != 'frontend']
    model_engines = {field: sum(row[field] for row in model_rows)
                     if all(row[field] is not None for row in model_rows) else None
                     for field in ('pss_bytes', 'rss_bytes')}
    return dict(timestamp=int(time.time()), uptime_seconds=round(time.monotonic() - START),
                container=memory.container(), gateway=gateway, engines=engines,
                model_engines=model_engines,
                components=components)


async def respond(writer, status, content_type, body, allow=None):
    headers = (f'HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n'
               'Cache-Control: no-store\r\nConnection: close\r\nX-Content-Type-Options: nosniff\r\n'
               "Content-Security-Policy: default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'\r\n")
    if allow is not None:
        headers += f'Allow: {allow}\r\n'
    writer.write((headers + '\r\n').encode('ascii') + body)
    await writer.drain()


async def serve(workers, host='0.0.0.0', port=8099, ingress_only=False, control=None):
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
                if method == 'GET' and path in ('/', '/monitor'):
                    page = SETTINGS_HTML if path == '/' and control is not None else HTML
                    await respond(writer, '200 OK', 'text/html; charset=utf-8', page.read_bytes())
                elif method == 'GET' and path == '/api/status':
                    await reply('200 OK', snapshot(workers))
                elif path in ('/', '/monitor', '/api/status'):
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
    print('Pulsar · веб-интерфейс включён (порт 8099)', flush=True)
    return server
