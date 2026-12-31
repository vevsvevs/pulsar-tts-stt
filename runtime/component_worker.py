"""Private Unix-socket workers. Keep inference imports out of the gateway."""

import asyncio
import os
import signal
import sys
import time
from pathlib import Path


async def gigaedge(socket, cfg, prepared):
    if not prepared:
        from shared_speech import serve
        return await serve(socket, cfg, standalone=True)

    # VITS consumes marked Russian text from the selected external profile.
    from gigaedge_models import prepare
    from graph_cache import edge_view, NATIVE

    # Normal idle unloading uses SIGTERM. Let the SDK directory and the
    # native bridge unwind before the private worker exits.
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    threads = cfg['threads']
    source = prepare('tts', acoustic_only=prepared) / 'model'
    with edge_view(source, threads) as folder:
        process = None
        try:
            # Load the SDK concurrently with Python imports. Consume the same
            # private handshake that Engine.bridge.open() expects.
            try:
                process = await asyncio.create_subprocess_exec(
                    str(NATIVE), '--acoustic', str(folder), str(threads),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, env=dict(os.environ, PULSAR_SDK_IDLE='1'))
            except OSError:
                # The normal bridge path reports the appropriate failure code.
                pass
            import output_mode
            output_mode.activate(cfg.get('mode', output_mode.ORIGINAL), threads, private=True)
            from gigaedge_tts import serve
            await serve(socket, folder, threads, 'GigaEdge · женский', prepared=prepared,
                        segmented=True, started=process, fallback=source)
        finally:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()


def tts(socket, argv):
    import settings
    cfg = settings.load()
    shared = '--prepared' in argv
    if argv and argv[0] == 'GigaEdge':
        try:
            asyncio.run(gigaedge(socket, cfg, shared))
        except asyncio.CancelledError:
            pass
    else:
        import output_mode
        import run
        output_mode.activate(cfg.get('mode', output_mode.ORIGINAL), cfg['threads'], private=True)
        run.main(uri='unix://' + socket, prepared=shared)


def frontend(socket, profile):
    import settings
    from frontend_pipeline import Pipeline, serve
    cfg = settings.load()
    # Workers are keyed by profile, independent of which voice starts first.
    if profile not in settings.FRONTEND_PROFILES:
        raise ValueError('Unknown text profile')
    cfg['frontend_profile'] = profile
    import diagnostics
    if cfg['frontend_profile'] == 'gigaedge':
        import shared_speech
        try:
            asyncio.run(shared_speech.serve(socket, cfg))
        except asyncio.CancelledError:
            pass
        return
    started = time.monotonic()
    try:
        pipeline = Pipeline(cfg)
    except Exception as exc:
        diagnostics.emit('Текстовый конвейер · ошибка загрузки · ' + diagnostics.code(exc))
        raise SystemExit(1) from None
    diagnostics.block('Текст', [f"Загрузка  {diagnostics.duration(time.monotonic()-started)}",
                               f"Профиль  {pipeline.profile}"])
    asyncio.run(serve(socket, pipeline))


async def stt(socket, argv):
    from recognition import Engine, prepack_enabled, with_stt
    from worker_memory import with_unload
    from settings import CONFIG, load
    import replacements
    from wyoming.server import AsyncEventHandler, AsyncServer

    label, folder, count = argv
    cfg = load()
    from model_ready import mark_model_ready

    class MeasuredEngine(Engine):
        private_stats = True
        stamp = CONFIG.stat().st_mtime_ns if CONFIG.exists() else None

        async def recognize(self, pcm, *, stats=None):
            # The gateway drains utterances before committing replacement changes.
            current = CONFIG.stat().st_mtime_ns if CONFIG.exists() else None
            if current != self.stamp:
                self.correct = replacements.build(load()['stt_replacements'])
                self.stamp = current
            return await super().recognize(pcm, stats=stats)

        def load(self):
            started = time.monotonic() if self.model is None else None
            super().load()
            if started is not None and self.model is not None:
                mark_model_ready(socket, started)

    # The gateway owns the idle timer. The worker's local timer is always zero.
    engine = MeasuredEngine(label, Path(folder), int(count), 0, cfg.get('stt_replacements', []),
                            prepack=prepack_enabled(cfg))

    class Base(AsyncEventHandler):
        async def handle_event(self, event):
            return False

    handler = with_unload(with_stt(Base, engine), socket, engine.suspend)
    await AsyncServer.from_uri('unix://' + socket).run(handler)


def install_idle_trim():
    # The gateway signals only an idle worker after its lease expires.
    # Python executes this handler on the main thread, not in libc's
    # asynchronous signal context. malloc_trim releases only free heap pages;
    # inference sessions and live buffers remain allocated.
    from worker_memory import trim
    signal.signal(signal.SIGUSR1, lambda _signal, _frame: trim())


if __name__ == '__main__':
    kind, socket, *args = sys.argv[1:]
    if kind == 'stt' or (kind == 'tts' and args[:1] != ['GigaEdge']):
        install_idle_trim()
    if kind == 'tts':
        tts(socket, args)
    elif kind == 'frontend':
        frontend(socket, *args)
    elif kind == 'stt':
        asyncio.run(stt(socket, args))
    elif kind == 'conversation':
        from gigaedge_conversation import serve
        folder, threads = args
        from worker import StartupReported
        try:
            asyncio.run(serve(socket, folder, int(threads)))
        except StartupReported:
            raise SystemExit(StartupReported.exit_code) from None
    else:
        sys.exit('Unknown model worker')
