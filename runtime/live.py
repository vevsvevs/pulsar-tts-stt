"""One persistent Wyoming gateway and independently replaceable model processes."""
import asyncio
import logging
import os
from pathlib import Path

import gigaam
import gigaedge_models as edge
import ha_discovery
import model_store
import recognition
import settings
from frontend_contract import KEYS
from gateway import FrontendWorker, Gateway, VoiceRouter, information
from worker import Worker

LOG = logging.getLogger('pulsar.live')
ACCESS = ('ha_url', 'ha_token', 'ha_allowed_ip')
TEXT = (*KEYS, 'frontend_threads', 'frontend_unload_with_tts')


class Runtime:
    def __init__(self, directory, token):
        self.directory = directory
        self.token = token
        self.gateway = Gateway({}, information(False, None))
        self.config = dict(settings.DEFAULTS, tts=False)
        self.lifecycle = self.discovery = None
        self.credentials = ({}, None)

    def access(self, cfg):
        if not cfg['conversation']:
            return {}, None
        if self.config['conversation'] and all(cfg[k] == self.config[k] for k in ACCESS):
            return self.credentials
        from gigaedge_conversation import BINARY
        from ha_assist import connection_settings
        try:
            env, peer = connection_settings(cfg, self.token)
            if not Path(BINARY).is_file() or (not self.token and not peer):
                raise ValueError()
            return env, peer
        except Exception as exc:
            raise settings.SettingsError('Проверьте параметры подключения разговорного агента к Home Assistant.') from exc

    def startup(self, saved):
        # A failed optional service must not prevent use of the dashboard or other services.
        cfg = saved.copy()
        errors = []
        try:
            model_store.migrate_bundled()
        except OSError:
            errors.append('Не удалось удалить старые файлы моделей из кэша.')
        try:
            credentials = self.access(cfg)
        except settings.SettingsError as exc:
            cfg['conversation'] = False
            credentials = ({}, None)
            errors.append(str(exc))
        engine = recognition.configure(cfg)
        if cfg['stt'] and (not engine or engine.label != cfg['stt_model']):
            cfg['stt'] = bool(engine)
            if engine:
                cfg['stt_model'] = engine.label
            errors.append('Выбранная модель распознавания недоступна. Проверьте подключение и сохраните настройки повторно.')
        # Only selected optional resources are restored. RAM stays lazy.
        for group in model_store.groups(dict(cfg, stt=False)):
            try:
                group.install()
            except Exception:
                errors.append(f'{group.label} · не удалось загрузить модель. Проверьте подключение к {group.source}.')
                cfg[group.service] = False
        if not errors:
            try:
                model_store.cleanup(cfg, startup=True)
            except OSError:
                errors.append('Не удалось очистить кэш. Проверьте доступ к каталогу данных.')
        return cfg, credentials, ' '.join(errors) or None

    async def cancel(self, task):
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self):
        await self.cancel(self.discovery)
        await self.cancel(self.lifecycle)
        await self.gateway.close()

    def frontend_task(self):
        workers = self.gateway.workers
        if 'frontend' not in workers:
            return None
        frontend = workers['frontend']
        if frontend.unload_with_tts:
            return asyncio.create_task(workers['tts'].reconcile_frontend())

        async def preload():
            try:
                await frontend.warmup()
            except Exception:
                LOG.warning('Pulsar · общий конвейер не готов; повтор при обращении')
        return asyncio.create_task(preload())

    def discover(self):
        if self.token:
            self.discovery = asyncio.create_task(
                ha_discovery.synchronize(self.token, self.gateway.info.data))

    async def switch(self, cfg, credentials, *, startup=False):
        old = self.config
        gateway = self.gateway
        workers = gateway.workers
        diff = {k for k in cfg if old[k] != cfg[k]}
        changed = lambda *keys: bool(diff.intersection(keys))
        update_tts = changed('tts', 'threads', 'mode')
        update_frontend = changed('tts', *TEXT)
        update_stt = changed('stt', 'stt_model', 'stt_threads')
        update_agent = changed('conversation', 'conversation_threads', *ACCESS)
        affected = set()
        if update_tts or update_frontend or changed('tts_model') or not cfg['keep_models']:
            affected.add('tts')
        if update_stt or changed('stt_replacements'):
            affected.add('stt')
        if update_agent:
            affected.add('conversation')

        # Prepare light descriptors first. No model is loaded while the old one is active.
        new = dict(workers)
        if update_frontend:
            new.pop('frontend', None)
            if cfg['tts'] and 'PULSAR_EXPERIMENT_FRONTEND' not in os.environ:
                new['frontend'] = FrontendWorker(self.directory, cfg['frontend_threads'],
                                                 cfg['frontend_unload_with_tts'])
        if update_tts:
            new.pop('tts', None)
            if cfg['tts']:
                new['tts'] = VoiceRouter(self.directory, cfg['tts_idle'] * 60, cfg['tts_model'],
                                         prepared='frontend' in new, frontend=new.get('frontend'))
        recognizer = None
        if cfg['stt']:
            label = cfg['stt_model']
            folder = gigaam.CACHE / gigaam.MODELS[label]
            recognizer = recognition.Engine(label, folder, cfg['stt_threads'], cfg['stt_idle'] * 60)
        if update_stt:
            new.pop('stt', None)
            if recognizer:
                new['stt'] = Worker('stt', label, self.directory, recognizer.idle,
                                    (label, str(folder), str(recognizer.threads)))
        env, peer = credentials
        if update_agent:
            new.pop('conversation', None)
            if cfg['conversation']:
                new['conversation'] = Worker('conversation', 'GigaEdge LLM', self.directory,
                                             cfg['conversation_idle'] * 60,
                                             (str(edge.CACHE / 'function_calling'), str(cfg['conversation_threads'])),
                                             supervisor_token=self.token, ha_env=env)
        handle = None
        if cfg['conversation']:
            from conversation import program
            handle = program(os.getenv('PULSAR_CHANNEL') == 'beta')
        info = information(cfg['tts'], recognizer, handle)
        refresh = ha_discovery.capabilities(info.data) != ha_discovery.capabilities(gateway.info.data)
        if refresh and self.token:
            # HA may tear down all platforms on a targeted entry reload.
            affected.update(gateway.active)
        async with gateway.drain(affected):
            if not startup:
                await asyncio.to_thread(settings.save, cfg)
            if update_frontend or update_tts:
                await self.cancel(self.lifecycle)
            retired = [w for k, w in workers.items() if new.get(k) is not w]
            if retired:
                await asyncio.gather(*(w.close() for w in retired), return_exceptions=True)
            if cfg['tts']:
                router = new['tts']
                router.default = cfg['tts_model']
                router.idle = cfg['tts_idle'] * 60
                router.frontend = new.get('frontend')
                for family, worker in router.workers.items():
                    worker.set_idle(router.idle)
                    worker.on_stopped = router.frontend_changed.set if cfg['frontend_unload_with_tts'] else None
                if update_tts:
                    print(f"Активный режим звука [{cfg['mode']}] · потоков {cfg['threads']}", flush=True)
            for name in ('stt', 'conversation'):
                if name in new:
                    new[name].set_idle(cfg[name + '_idle'] * 60)
            workers.clear()
            workers.update(new)
            gateway.info, gateway.conversation_peer = info, peer
            self.config, self.credentials = cfg, credentials
            if update_tts or update_frontend:
                self.lifecycle = self.frontend_task()
            warning = None
            if not startup:
                try:
                    await asyncio.to_thread(model_store.cleanup, cfg)
                except OSError:
                    warning = 'Настройки применены. Не удалось полностью очистить кэш.'
        if recognizer:
            try:
                os.utime(recognizer.folder, follow_symlinks=False)
            except OSError:
                LOG.warning('Pulsar · не удалось отметить последний комплект STT')
        if refresh and not startup and self.token:
            await self.cancel(self.discovery)
            self.discover()
        return warning
