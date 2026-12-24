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


def snapshot(workers):
    components = []
    for name in ('tts', 'stt', *(['conversation'] if 'conversation' in workers else [])):
        worker = workers.get(name)
        if worker is None:
            components.append(dict(name=name, state='disabled', pid=None, rss_bytes=0, pss_bytes=0))
        else:
            row = worker.status()
            row.update(memory.tree(row['pid']) if row['pid'] is not None else memory.process(None))
            components.append(row)
    gateway = memory.process(os.getpid())
    return dict(timestamp=int(time.time()), uptime_seconds=round(time.monotonic() - START),
                container=memory.container(), gateway=gateway, components=components)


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
