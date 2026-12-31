"""One persistent Wyoming gateway and independently replaceable model processes."""
import asyncio
import logging
import os
from pathlib import Path

import diagnostics
import gigaam
import gigaedge_models as edge
import ha_discovery
import model_store
import recognition
import settings
from gateway import FrontendWorker, Gateway, VoiceRouter, information
from worker import Worker

LOG = logging.getLogger('pulsar.live')
ACCESS = ('ha_url', 'ha_token', 'ha_allowed_ip')


class Runtime:
    def __init__(self, directory, token):
        self.directory = directory
        self.token = token
        self.gateway = Gateway({}, information(False, None))
        self.config = dict(settings.DEFAULTS, tts=False)
        self.lifecycle = self.discovery = self.stt_warmup = self.tts_warmup = None
        # Serialize only the initial background loads, never public requests.
        self.startup_load = asyncio.Lock()
        self.credentials = ({}, None)
        self.saved = self.config
        self.changes = asyncio.Lock()
        self.pending_areas = set()
        self._voice_only = None

    @property
    def voice_session(self):
        return self.gateway.voice_session

    async def _close_voice_session(self):
        # The conversation worker owns its own socket. Only the small
        # STT/TTS-only session is owned and closed by Runtime.
        session, self._voice_only = self._voice_only, None
        if session is not None:
            self.gateway.voice_session = None
            await asyncio.to_thread(session.close)

    async def _bind_voice_session(self):
        workers = self.gateway.workers
        agent = workers.get('conversation')
        if self.token and agent is None and 'stt' in workers and 'tts' in workers:
            if self._voice_only is None:
                from assist_session import VoiceSession
                try:
                    session = VoiceSession(self.token)
                    session.start()
                except Exception as exc:
                    diagnostics.emit('TTS · ранняя загрузка недоступна · ' + diagnostics.code(exc))
                    return
                self._voice_only = session
            self.gateway.voice_session = self._voice_only
            return
        await self._close_voice_session()
        self.gateway.voice_session = agent.api if agent is not None and 'tts' in workers else None

    def area_choices(self, value, *, cached=False):
        if cached:
            worker = self.gateway.workers.get('conversation')
            if worker and all(value[k] == self.config[k] for k in ('ha_url', 'ha_token')):
                return worker.api.areas
            return None
        from ha_assist import AssistCore
        try:
            if value['ha_url'] and value['ha_token']:
                api = AssistCore(value['ha_token'], value['ha_url'], self.token)
            elif self.token and not value['ha_url'] and not value['ha_token']:
                api = AssistCore(self.token, None, self.token)
            else:
                raise ValueError()
            return api.list_areas()
        except Exception:
            raise settings.SettingsError('Не удалось получить помещения. Проверьте подключение к Home Assistant.') from None

    def _area_removed(self, worker, area_id):
        task = asyncio.create_task(self._forget_area(worker, area_id))
        self.pending_areas.add(task)
        task.add_done_callback(self.pending_areas.discard)

    async def _forget_area(self, worker, area_id):
        # Serialize a registry change with user saves. Never rewrite a newer
        # worker's profile or persist the reduced startup configuration.
        async with self.changes:
            if (self.gateway.workers.get('conversation') is not worker or
                    self.config['conversation_area_id'] != area_id):
                return
            self.config['conversation_area_id'] = self.saved['conversation_area_id'] = ''
            try:
                await asyncio.to_thread(settings.forget_area, area_id, self.saved)
            except (OSError, settings.SettingsError):
                LOG.warning('Pulsar Conversation · не удалось сохранить сброс помещения')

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
        self.saved = saved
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
        await self.cancel(self.stt_warmup)
        await self.cancel(self.tts_warmup)
        await self.gateway.close()
        await self._close_voice_session()
        if self.pending_areas:
            await asyncio.gather(*self.pending_areas)

    async def _preload_stt(self, worker):
        # No synthetic utterance, Assist trigger, or delay to the public listener.
        async with self.startup_load:
            if worker.idle:  # The timer may have changed while waiting for another model.
                return
            try:
                await worker.preload_stt()
            except Exception as exc:
                diagnostics.emit('STT · не удалось подготовить модель · ' + diagnostics.code(exc)
                                 + ' · повтор при распознавании')
            await worker.finish_startup()

    async def _preload_tts(self, router):
        async with self.startup_load:
            await router.prepare_voices()

    def frontend_task(self):
        workers = self.gateway.workers
        if 'frontend' not in workers:
            return None
        return asyncio.create_task(workers['tts'].reconcile_frontend())

    def discover(self):
        if self.token:
            self.discovery = asyncio.create_task(
                ha_discovery.synchronize(self.token, self.gateway.info.data))

    async def switch(self, cfg, credentials, *, startup=False):
        async with self.changes:
            return await self._switch(cfg, credentials, startup=startup)

    async def _switch(self, cfg, credentials, *, startup):
        old = self.config
        gateway = self.gateway
        workers = gateway.workers
        diff = {k for k in cfg if old[k] != cfg[k]}
        changed = lambda *keys: bool(diff.intersection(keys))
        update_frontend = changed('tts', 'threads', 'mode', 'frontend_profile', 'gigaedge_frontend_profile')
        # A native shared voice belongs to the SDK process. Changing its
        # ownership or changing between native and prepared requires a new worker.
        update_tts = changed('tts', 'threads', 'mode', 'gigaedge_frontend_profile') or (
            changed('frontend_profile') and 'gigaedge' in (old['frontend_profile'], cfg['frontend_profile']))
        prepack = recognition.prepack_enabled(cfg)
        update_stt = changed('stt', 'stt_model', 'stt_threads') or prepack != recognition.prepack_enabled(old)
        update_agent = (changed('conversation', 'conversation_threads', 'conversation_gender',
                                'conversation_area_id', *ACCESS) or
                        settings.agent_persona(cfg) != settings.agent_persona(old))
        affected = set()
        if update_tts or update_frontend or changed('tts_model', 'log_tts_text', 'tts_keep_processes'):
            affected.add('tts')
        if update_stt or changed('stt_replacements', 'stt_keep_processes'):
            affected.add('stt')
        if update_agent or changed('log_dialogues'):
            affected.add('conversation')

        # Prepare light descriptors first. No model is loaded while the old one is active.
        new = dict(workers)
        if update_frontend:
            new.pop('frontend', None)
            new.pop('frontend_gigaedge', None)
            if cfg['tts'] and 'PULSAR_EXPERIMENT_FRONTEND' not in os.environ:
                alisa = cfg['frontend_profile']
                giga = cfg['gigaedge_frontend_profile']
                # An unchanged external profile may move between the dedicated
                # and the shared slot. Rebind its users only after draining.
                reusable = {} if update_tts else {w.profile: w for w in workers['tts'].frontends}

                def processor(profile):
                    return reusable.get(profile) or FrontendWorker(self.directory, cfg['threads'], profile)

                new['frontend'] = processor(alisa)
                # With a native GigaEdge profile the SDK handles text internally,
                # in Alisa's SDK if shared, or directly in the voice worker.
                if giga not in ('gigaedge', alisa):
                    new['frontend_gigaedge'] = processor(giga)
        frontend = new.get('frontend')
        giga_frontend = new.get('frontend_gigaedge')
        if frontend and cfg['gigaedge_frontend_profile'] == frontend.profile != 'gigaedge':
            giga_frontend = frontend
        if update_tts:
            new.pop('tts', None)
            if cfg['tts']:
                new['tts'] = VoiceRouter(self.directory, cfg['tts_idle'] * 60, cfg['tts_model'],
                                         prepared=frontend is not None, frontend=frontend,
                                         giga_frontend=giga_frontend)
        recognizer = None
        if cfg['stt']:
            label = cfg['stt_model']
            folder = gigaam.CACHE / gigaam.MODELS[label]
            recognizer = recognition.Engine(label, folder, cfg['stt_threads'], cfg['stt_idle'] * 60,
                                            prepack=prepack)
        if update_stt:
            new.pop('stt', None)
            if recognizer:
                new['stt'] = Worker('stt', label, self.directory, recognizer.idle,
                                    (label, str(folder), str(recognizer.threads)))
        env, peer = credentials
        if update_agent:
            new.pop('conversation', None)
            if cfg['conversation']:
                from conversation_worker import ConversationWorker
                loop = asyncio.get_running_loop()
                agent = ConversationWorker(
                    self.directory, cfg['conversation_idle'] * 60, edge.CONVERSATION,
                    cfg['conversation_threads'], settings.agent_persona(cfg), self.token, env,
                    auto_gender=cfg['conversation_gender'] == 'auto',
                    default_area=cfg['conversation_area_id'],
                    on_removed=lambda area: loop.call_soon_threadsafe(self._area_removed, agent, area))
                new['conversation'] = agent
        handle = None
        if cfg['conversation']:
            from conversation import program
            handle = program()
        info = information(cfg['tts'], recognizer, handle)
        refresh = ha_discovery.capabilities(info.data) != ha_discovery.capabilities(gateway.info.data)
        if refresh and self.token:
            # HA may tear down all platforms on a targeted entry reload.
            affected.update(gateway.active)
        async with gateway.drain(affected):
            if not startup:
                await asyncio.to_thread(settings.save, cfg)
            if update_frontend or update_tts:
                await self.cancel(self.tts_warmup)
                self.tts_warmup = None
                await self.cancel(self.lifecycle)
            if update_stt:
                await self.cancel(self.stt_warmup)
                self.stt_warmup = None
            retired = [w for w in workers.values() if w not in new.values()]
            if retired:
                await asyncio.gather(*(w.close() for w in retired), return_exceptions=True)
            if cfg['tts']:
                router = new['tts']
                if not update_tts and changed('frontend_profile'):
                    # Piper's phonemizer is a process singleton bound to a dictionary.
                    await router.workers['Alisa'].unload()
                router.default = cfg['tts_model']
                router.idle = cfg['tts_idle'] * 60
                router.bind(frontend, giga_frontend)
                retain = cfg['tts_keep_processes'] and router.idle > 0
                for text in router.frontends:
                    await text.set_retention(retain)
                for family, worker in router.workers.items():
                    worker.set_idle(router.idle)
                    await worker.set_retention(retain)
                if update_tts:
                    print(f"Активный режим звука [{cfg['mode']}] · потоков {cfg['threads']}", flush=True)
            for name in ('stt', 'conversation'):
                if name in new:
                    new[name].set_idle(cfg[name + '_idle'] * 60)
            if 'stt' in new:
                await new['stt'].set_retention(cfg['stt_keep_processes'] and cfg['stt_idle'] > 0)
            workers.clear()
            workers.update(new)
            await self._bind_voice_session()
            if 'conversation' in workers:
                workers['conversation'].hint_voice = gateway.hint_voice if 'tts' in workers else None
            gateway.info, gateway.conversation_peer = info, peer
            self.config, self.credentials = cfg, credentials
            diagnostics.configure(cfg, startup, self.token)
            if startup or update_agent or update_stt or update_tts:
                diagnostics.block('Службы', [
                    f"TTS  {cfg['tts_model'].replace(' · ', ' ') if cfg['tts'] else 'выкл'}",
                    f"STT  {cfg['stt_model'] if cfg['stt'] else 'выкл'}",
                    f"Упаковка весов  {'да' if prepack else 'нет'}",
                    f"LLM  {'GigaEdge' if cfg['conversation'] else 'выкл'}",
                    f"Потоки  TTS {cfg['threads']}"
                    f"  STT {cfg['stt_threads']}  LLM {cfg['conversation_threads']}"])
            if not startup:
                self.saved = cfg
            if (cfg['stt'] and not cfg['stt_idle'] and (startup or update_stt or changed('stt_idle'))
                    and (not self.stt_warmup or self.stt_warmup.done())):
                self.stt_warmup = asyncio.create_task(self._preload_stt(new['stt']))
            if startup and cfg['tts']:
                self.tts_warmup = asyncio.create_task(self._preload_tts(new['tts']))
            if update_agent and cfg['conversation']:
                if startup:
                    new['conversation'].startup_load = self.startup_load
                new['conversation'].start()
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
                LOG.warning('Pulsar TTS/STT · не удалось отметить последний комплект STT')
        if refresh and not startup and self.token:
            await self.cancel(self.discovery)
            self.discover()
        return warning
