"""Start the persistent dashboard and Wyoming listener once per container."""
import asyncio
import os
import signal
import tempfile

import model_store
import settings
from live import Runtime
from monitor import serve as monitor_serve
from web_settings import SettingsControl


async def main(token):
    model_store.start_cache_session()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    with tempfile.TemporaryDirectory(prefix='pulsar-') as directory:
        runtime = Runtime(directory, token)
        cfg = dict(settings.DEFAULTS)
        try:
            cfg = settings.load(supervisor_token=token)
            settings.migrate_supervised(cfg, token)
            if token and not settings.CONFIG.exists():
                raise settings.SettingsError('Не удалось сохранить импортированные настройки')
            enabled, credentials, error = await asyncio.to_thread(runtime.startup, cfg)
            await runtime.switch(enabled, credentials, startup=True)
        except settings.SettingsError as exc:
            error = str(exc)
        except Exception as exc:
            error = 'Не удалось запустить движки. Проверьте настройки и журнал приложения.'
            print('Pulsar TTS/STT · ошибка запуска', type(exc).__name__, flush=True)
        control = SettingsControl(cfg, bool(token), runtime, error=error)
        gateway = runtime.gateway
        server = await asyncio.start_server(gateway.handle, '0.0.0.0', 10200)
        dashboard = await monitor_serve(gateway.workers, ingress_only=bool(token), control=control)
        print('Wyoming TCP 10200', flush=True)
        if not error or gateway.workers:
            runtime.discover()
        try:
            await stop.wait()
        finally:
            server.close()
            dashboard.close()
            await asyncio.gather(server.wait_closed(), dashboard.wait_closed())
            await control.close()
            await runtime.close()


if __name__ == '__main__':
    os.environ.setdefault('TTS_THREADS', '1')
    os.environ.pop('PULSAR_HA_URL', None)
    os.environ.pop('PULSAR_HA_TOKEN', None)
    asyncio.run(main(os.environ.pop('SUPERVISOR_TOKEN', None)))
