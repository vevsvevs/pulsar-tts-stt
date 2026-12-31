"""Settings write boundary. No secrets in read responses or logs."""
import asyncio
import hmac

import model_store
import os
import secrets
from pathlib import Path

import settings


class SettingsControl:
    def __init__(self, value, supervised, runtime, *, error=None, token_path=Path('/data/web-admin.token')):
        self.value = value
        self.supervised = supervised
        self.runtime = runtime
        self.error = error
        self.csrf = secrets.token_urlsafe(32)
        self.task = None
        self.review = None
        self.result = {}
        self.expiry = None
        self.admin = None
        if not supervised:
            try:
                fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, 'w') as stream:
                    stream.write(secrets.token_urlsafe(32) + '\n')
            if token_path.is_symlink() or not token_path.is_file():
                raise RuntimeError('Invalid local web administrator credential')
            os.chmod(token_path, 0o600)
            self.admin = token_path.read_text().strip()
            if len(self.admin) < 32:
                raise RuntimeError('Invalid local web administrator credential')

    def allowed(self, headers):
        if self.supervised:
            return True  # monitor server already checks the actual ingress peer
        received = headers.get('authorization', '')
        return hmac.compare_digest(received.encode(), ('Bearer ' + self.admin).encode())

    def view(self):
        try:
            size = model_store.stt_cache_size()
        except OSError:
            size = None
        limit = settings.thread_limit()
        return dict(settings=settings.public(settings.effective(self.value, limit)), csrf=self.csrf, cache_size=size,
                    operation=self.result,
                    supervised=self.supervised, error=self.error,
                    choices=dict(voices=settings.VOICES, stt_models=settings.STT_MODELS, modes=settings.MODES,
                                 frontend_profiles=settings.FRONTEND_CHOICES, threads=list(range(1, limit + 1))))

    def check_origin(self, headers):
        if not hmac.compare_digest(headers.get('x-pulsar-csrf', '').encode(), self.csrf.encode()):
            raise PermissionError()
        if headers.get('sec-fetch-site', '') not in ('', 'same-origin', 'same-site'):
            raise PermissionError()

    def connection(self, patch):
        if 'ha_token' not in patch:
            token = self.value.get('ha_token', '')
            if token and patch.get('ha_url', self.value['ha_url']) != self.value['ha_url']:
                raise settings.SettingsError('При смене адреса Home Assistant введите токен заново.')
            patch = dict(patch, ha_token=token)
        return patch

    async def areas(self, body, headers):
        self.check_origin(headers)
        if not isinstance(body, dict) or set(body) - {'ha_url', 'ha_token', 'cached'}:
            raise settings.SettingsError('Некорректный запрос')
        cached = body.get('cached') is True
        patch = self.connection({k: v for k, v in body.items() if k != 'cached'})
        cfg = settings.validate({**self.value, **patch})
        areas = await asyncio.to_thread(self.runtime.area_choices, cfg, cached=cached)
        return dict(areas=areas, selected=self.value['conversation_area_id'])

    def submit(self, body, headers):
        if self.task and not self.task.done():
            raise settings.SettingsError('Предыдущее изменение ещё выполняется')
        self.check_origin(headers)
        if isinstance(body, dict) and set(body) == {'confirm'}:
            if self.review is None or body['confirm'] != self.result['id']:
                raise settings.SettingsError('Подтверждение устарело. Сохраните настройки повторно.')
            value, pending = self.review
            self.clear_review()
            return self.start(self.commit(value, pending), 'applying')
        value = self.validate(body)
        self.clear_review()
        if value == self.value and self.error is None and not value['conversation']:
            return dict(state='unchanged')
        return self.start(self.check(value), 'checking')

    def validate(self, body):
        if not isinstance(body, dict) or not isinstance(body.get('settings'), dict) or set(body) - {'settings', 'clear_token'}:
            raise settings.SettingsError('Некорректный запрос')
        patch = body['settings']
        if type(body.get('clear_token', False)) is not bool:
            raise settings.SettingsError('Некорректный запрос')
        patch = self.connection(dict(patch, ha_token='') if body.get('clear_token') else patch)
        limit = settings.thread_limit()
        value = settings.validate({**settings.effective(self.value, limit), **patch})
        settings.check_threads(value, limit)
        if value['conversation'] and not value['conversation_area_id']:
            raise settings.SettingsError('Выберите помещение по умолчанию.')
        return value

    async def check_area(self, value):
        if value['conversation']:
            areas = await asyncio.to_thread(self.runtime.area_choices, value)
            if value['conversation_area_id'] not in areas:
                raise settings.SettingsError('Выберите помещение по умолчанию из списка Home Assistant.')

    def clear_review(self):
        if self.expiry:
            self.expiry.cancel()
        self.expiry = self.review = None

    def start(self, coroutine, state):
        identity = secrets.token_urlsafe(24)
        self.result = dict(id=identity, state=state)

        async def run():
            try:
                result = await coroutine
            except settings.SettingsError as exc:
                result = dict(state='error', message=str(exc))
            except TimeoutError:
                result = dict(state='error', message='Завершите активный запрос и повторите сохранение.')
            except Exception as exc:
                print('Pulsar TTS/STT · настройки', type(exc).__name__, flush=True)
                result = dict(state='error', message='Не удалось применить настройки. Проверьте журнал и свободное место.')
            self.result = dict(id=identity, **result)
        self.task = asyncio.create_task(run())
        return self.result

    async def check(self, value, warnings=None, restored=None):
        await self.check_area(value)
        if value == self.value and self.error is None and not warnings:
            return dict(state='unchanged')
        pending, issues, reset = await asyncio.to_thread(model_store.plan, value, self.value)
        issues = (warnings or []) + issues
        reset = {**(restored or {}), **reset}
        if value == self.value and issues:
            return dict(state='unchanged', warnings=issues, restored=reset)
        rows = model_store.describe(pending)
        if rows or issues:
            self.review = value, pending
            self.expiry = asyncio.get_running_loop().call_later(300, self.clear_review)
            return dict(state='review', downloads=rows, warnings=issues, restored=reset)
        return await self.commit(value, pending)

    async def commit(self, value, pending):
        # The limit may have changed while waiting for confirmation.
        settings.check_threads(value)
        credentials = await asyncio.to_thread(self.runtime.access, value)
        loop = asyncio.get_running_loop()
        identity = self.result['id']

        def progress(name, done, total):
            if self.result.get('id') == identity and self.result['state'] in ('applying', 'downloading'):
                self.result = dict(id=identity, state='downloading', name=name, done=done, total=total)

        if pending:
            failed = await asyncio.to_thread(model_store.install, pending,
                                             lambda *args: loop.call_soon_threadsafe(progress, *args))
            if failed:
                field, restored = model_store.revert(value, self.value, failed)
                warning = dict(field=field, name=failed.label, interrupted=True)
                return await self.check(value, [warning], restored)
        # The registry can change while a download or confirmation is pending.
        await self.check_area(value)
        settings.check_threads(value)
        self.result = dict(id=identity, state='switching')
        warning = await self.runtime.switch(value, credentials)
        self.value = value
        self.csrf = secrets.token_urlsafe(32)
        self.error = None
        return dict(state='done', message=warning or 'Настройки применены')

    async def close(self):
        self.clear_review()
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
