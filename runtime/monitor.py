"""Tiny, optional, read-only Ingress dashboard; no background polling."""

import asyncio
import contextlib
import json
import os
import time
from pathlib import Path

import memory

START = time.monotonic()
HTML = Path(__file__).with_name('monitor.html')


def weights_bytes(worker, row):
    """Actual bytes of main model files present on disk, not a RAM estimate."""
    name = row['name']
    if name == 'tts':
        if row.get('model_family') == 'GigaEdge':
            root = Path('/data/gigaedge/tts/model')
        else:
            root = Path('/voice')
    elif name == 'stt' and len(getattr(worker, 'args', ())) >= 2:
        root = Path(worker.args[1])
    elif name == 'conversation' and getattr(worker, 'args', ()):
        root = Path(worker.args[0]) / 'model'
    else:
        return None
    try:
        # GigaEdge includes separate .onnx.data tensors; use only model files.
        paths = [p for p in root.rglob('*') if p.name.endswith(('.onnx', '.onnx.data', '.gguf')) and p.is_file()]
        return sum(p.stat().st_size for p in paths) if paths else None
    except OSError:
        return None


def snapshot(workers):
    components = []
    index = memory.process_index()
    for name in ('tts', 'stt', 'conversation'):
        worker = workers.get(name)
        if worker is None:
            components.append(dict(name=name, state='disabled', pid=None, rss_bytes=0,
                                   pss_bytes=0, weights_bytes=None, process_count=0))
            continue
        row = worker.status()
        if name == 'tts' and 'models' in row:
            for model in row['models']:
                model.update(memory.tree(model['pid'], index))
                model['weights_bytes'] = weights_bytes(worker, model)
            # PSS adds across process trees without double-counting shared
            # pages. If any PSS is unavailable expose RSS as fallback.
            for field in ('rss_bytes', 'pss_bytes', 'process_count'):
                values = [m[field] for m in row['models']]
                row[field] = sum(values) if all(v is not None for v in values) else None
            sizes = [m['weights_bytes'] for m in row['models'] if m['weights_bytes'] is not None]
            row['weights_bytes'] = sum(sizes) if sizes else None
        else:
            row.update(memory.tree(row['pid'], index))
            row['weights_bytes'] = weights_bytes(worker, row)
        components.append(row)
    gateway = memory.process(os.getpid())
    # The TTS row already aggregates both worker trees. Never sum them again.
    engines = {field: sum(row[field] for row in components)
               if all(row[field] is not None for row in components) else None
               for field in ('pss_bytes', 'rss_bytes')}
    alisa = next((model for row in components for model in row.get('models', ())
                  if model.get('model_family') == 'Alisa'), None)
    auxiliary = {'name': 'Silero Stress', 'included_in': 'Alisa',
                 'resident': bool(alisa and alisa['pid'] is not None)}
    return dict(timestamp=int(time.time()), uptime_seconds=round(time.monotonic() - START),
                container=memory.container(), gateway=gateway, engines=engines,
                auxiliary=auxiliary, components=components)


async def respond(writer, status, content_type, body):
    headers = (f'HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n'
               'Cache-Control: no-store\r\nConnection: close\r\nX-Content-Type-Options: nosniff\r\n'
               "Content-Security-Policy: default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'\r\n\r\n")
    writer.write(headers.encode('ascii') + body)
    await writer.drain()


async def serve(workers, host='0.0.0.0', port=8099, ingress_only=False):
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
                method, path, _ = line.decode('ascii').strip().split()
                size = 0
                while (line := await reader.readline()) not in (b'\r\n', b'\n', b''):
                    size += len(line)
                    if size > 8192:
                        return
                if method != 'GET':
                    await respond(writer, '405 Method Not Allowed', 'text/plain', b'GET only')
                elif path == '/':
                    await respond(writer, '200 OK', 'text/html; charset=utf-8', HTML.read_bytes())
                elif path == '/api/status':
                    body = json.dumps(snapshot(workers), ensure_ascii=False).encode('utf-8')
                    await respond(writer, '200 OK', 'application/json; charset=utf-8', body)
                else:
                    await respond(writer, '404 Not Found', 'text/plain', b'Not Found')
        except (TimeoutError, OSError, UnicodeError, ValueError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
    server = await asyncio.start_server(handle, host, port, limit=16384)
    print('Pulsar · мониторинг включён (порт 8099, только чтение)', flush=True)
    return server
