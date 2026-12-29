"""Framed local text API. Only the lab can override GigaEdge's SDK route."""
import asyncio
import struct
import time

import diagnostics

LIMIT = 64000
U32 = struct.Struct("<I")
MEASURE = 1 << 31
PREVIEW = 1 << 30
GIGA = 1 << 29
PREVIEW_BYTES = 8192
TIMES = struct.Struct('<3d')

# Outside the allowed request size, independent of the measurement flags.
ATTACH = 1 << 28
DETACH = ATTACH + 1
SUSPEND = ATTACH + 2
RESUME = ATTACH + 3


def resolve(profile, giga):
    return 'gigaedge' if giga or profile == 'auto' else profile


class Pipeline:
    def __init__(self, cfg, *, route=None):
        self.profile = resolve(cfg['frontend_profile'], False)
        self.threads = cfg['frontend_threads']
        self.route = route
        if route not in (None, 'structured', 'full'):
            raise ValueError('Unknown synthesis route')
        self.native = self.external = None
        self._load()

    def _load(self):
        if self.profile == 'gigaedge':
            self._open_native(False)
        elif self.external is None:
            from mitrokun_profiles import Mitrokun
            self.external = Mitrokun(self.profile, self.threads)

    async def control(self, op):
        if op == SUSPEND:
            from worker_memory import release
            self.close()
            release()
        elif op == RESUME:
            self._load()
        else:
            raise ValueError('Invalid text worker command')

    def _open_native(self, normalize_only):
        if self.native is None:
            from experiment_frontend import Frontend
            from gigaedge_models import prepare
            self.native = Frontend(prepare('tts') / 'model',
                                   stages='nf' if normalize_only else None, threads=self.threads)
        return self.native

    def _convert(self, text, *, normalize_only=False):
        native = self._open_native(normalize_only)
        try:
            return native.transform(text, 'N') if normalize_only else native.normalize(text)
        except Exception:
            # A broken IPC channel cannot be reused. Let the next request
            # start a clean worker without ever replaying the current request.
            self.native = None
            native.close()
            raise

    def prepare(self, raw, timings=None, preview=None, giga=False):
        if not raw.strip():
            return raw
        start = time.monotonic()
        text = raw.replace('\x00', '')
        mid = start
        normalized = ''
        if self.profile == 'gigaedge' or (giga and self.route is None):
            # Alisa accepts Unicode stresses. GigaEdge already has the whole SDK.
            result = text if giga else self._convert(text)
        elif giga and self.route == 'structured':
            # Preserve time, fractional units and dates until the SDK sees them.
            normalized = self._convert(text, normalize_only=True)
            mid = time.monotonic()
            result = self.external.accent(normalized)
        else:
            result = self.external.prepare(text)
        if preview is not None and normalized:
            preview.append(normalized[:2048].encode('utf-8')[:PREVIEW_BYTES])
        if timings is not None:
            end = time.monotonic()
            timings[:] = (mid-start, 0., end-mid) if normalized else (end-start, 0., 0.)
        return result

    def close(self):
        if self.native is not None:
            self.native.close()
            self.native = None
        if self.external is not None:
            self.external.close()
            self.external = None


async def serve(socket, pipeline):
    lock = asyncio.Lock()
    async def request(reader, writer):
        try:
            async with asyncio.timeout(90) as timeout:
                try:
                    n = U32.unpack(await reader.readexactly(4))[0]
                except asyncio.IncompleteReadError as exc:
                    if not exc.partial: return  # readiness probe, no request
                    raise
                if n in (ATTACH, DETACH, SUSPEND, RESUME) and hasattr(pipeline, 'control'):
                    timeout.reschedule(asyncio.get_running_loop().time() + 480)
                    async with lock:
                        await pipeline.control(n)
                    writer.write(U32.pack(0))
                    await writer.drain()
                    return
                measure = bool(n & MEASURE)
                preview = [] if n & PREVIEW else None
                giga = bool(n & GIGA)
                n &= ~(MEASURE | PREVIEW | GIGA)
                if not 0 < n <= LIMIT: raise ValueError('text size')
                text = (await reader.readexactly(n)).decode('utf-8')
                async with lock:
                    if hasattr(pipeline, 'prepare_async'):
                        timings = [0., 0., 0.]
                        result = await pipeline.prepare_async(text, timings)
                    else:
                        timings = [0., 0., 0.] if measure or preview is not None else None
                        pending = asyncio.create_task(asyncio.to_thread(
                            pipeline.prepare, text, timings, preview, giga))
                        try:
                            result = await asyncio.shield(pending)
                        except asyncio.CancelledError:
                            # A timeout cannot stop native inference. Don't let
                            # SUSPEND release the normalizer while it is in use.
                            await pending
                            raise
                out = result.encode('utf-8')
                if len(out) > LIMIT * 4: raise ValueError('prepared size')
                writer.write(U32.pack(len(out)) + out + (TIMES.pack(*timings) if measure else b''))
                if preview is not None:
                    sample = preview[0] if preview else b''
                    writer.write(U32.pack(len(sample)) + sample)
                await writer.drain()
        except Exception as exc:
            diagnostics.emit('Текстовый конвейер · ошибка обработки · ' + diagnostics.code(exc))
            try:
                writer.write(U32.pack(0xffffffff)); await writer.drain()
            except (OSError, RuntimeError): pass
        finally:
            writer.close()
            try: await writer.wait_closed()
            except OSError: pass
    server = await asyncio.start_unix_server(request, socket)
    try:
        async with server: await server.serve_forever()
    finally: pipeline.close()


async def prepare(worker, text, *, giga=False):
    if not text.strip(): return text
    raw = text.encode('utf-8')
    if len(raw) > LIMIT: raise ValueError('text size')
    trace = diagnostics.current()
    measure = bool(trace and trace.detail)
    preview = bool(trace and trace.want_text())
    with diagnostics.phase('подготовка текста', 120):
        result, normalized = await _exchange(worker, raw, trace, measure, preview, giga)
    if trace:
        trace.prepared(text, normalized, result)
    return result


async def _exchange(worker, raw, trace, measure, preview, giga):
    async with worker.connection() as (reader, writer):
        async with asyncio.timeout(120):
            flags = (MEASURE if measure else 0) | (PREVIEW if preview else 0) | (GIGA if giga else 0)
            writer.write(U32.pack(len(raw) | flags) + raw)
            await writer.drain()
            n = U32.unpack(await reader.readexactly(4))[0]
            if n > LIMIT * 4: raise RuntimeError('Frontend failed')
            result = (await reader.readexactly(n)).decode('utf-8')
            if measure:
                data = TIMES.unpack(await reader.readexactly(TIMES.size))
                for label, seconds in zip(('нормализация', 'иностранные слова', 'ударения'), data):
                    trace.add(label, seconds)
            normalized = ''
            if preview:
                n = U32.unpack(await reader.readexactly(4))[0]
                if n > PREVIEW_BYTES:
                    raise RuntimeError('Invalid diagnostic frame')
                normalized = (await reader.readexactly(n)).decode('utf-8', 'ignore')
            return result, normalized


class SentenceBuffer:
    """Transport framing only. Preserve original punctuation for the selected SDK."""
    def __init__(self):
        from wyoming_piper.sentence_boundary import SENTENCE_BOUNDARY_RE, BREAK_RE
        self.rules = (SENTENCE_BOUNDARY_RE, BREAK_RE)
        self.pending = ''
        self.total = 0

    def feed(self, text):
        self.total += len(text.encode('utf-8'))
        if self.total > LIMIT:
            raise ValueError('text size')
        self.pending += text
        # Keep adjacent sentences together within a chunk, preserving SDK pause metadata.
        end = 0
        # A Wyoming client can wait for audio after sending a sentence plus
        # whitespace. Exercise the upstream abbreviation and list guards
        # with a possible next initial only in the lookahead. Neither the
        # probe nor an incomplete decimal ("18." + "5") reaches the voice.
        for rule in self.rules:
            probe = self.pending
            if rule is self.rules[0] and probe[-1:].isspace():
                probe += 'А'
            for match in rule.finditer(probe):
                if match.end() <= len(self.pending):
                    end = max(end, match.end())
        if not end:
            return []
        segment, self.pending = self.pending[:end], self.pending[end:]
        return [segment] if segment.strip() else []

    def finish(self):
        last, self.pending = self.pending, ''
        return last
