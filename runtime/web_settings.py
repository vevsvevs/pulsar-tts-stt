"""Settings write boundary. No secrets in read responses or logs."""
import hmac
import os
import secrets
from pathlib import Path

import settings


class SettingsControl:
    def __init__(self, value, supervised, restart, *, error=None, token_path=Path('/data/web-admin.token')):
        self.value = value
        self.supervised = supervised
        self.restart = restart
        self.error = error
        self.csrf = secrets.token_urlsafe(32)
        self.pending = False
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
        return dict(settings=settings.public(self.value), csrf=self.csrf,
                    supervised=self.supervised, error=self.error,
                    choices=dict(voices=settings.VOICES, stt_models=settings.STT_MODELS, modes=settings.MODES))

    def apply(self, body, headers):
        if self.pending:
            raise settings.SettingsError('Приложение уже перезапускается')
        if not hmac.compare_digest(headers.get('x-pulsar-csrf', '').encode(), self.csrf.encode()):
            raise PermissionError()
        if headers.get('sec-fetch-site', '') not in ('', 'same-origin', 'same-site'):
            raise PermissionError()
        if not isinstance(body, dict) or not isinstance(body.get('settings'), dict) or set(body) - {'settings', 'clear_token'}:
            raise settings.SettingsError('Некорректный запрос')
        patch = body['settings']
        if type(body.get('clear_token', False)) is not bool:
            raise settings.SettingsError('Некорректный запрос')
        if 'ha_token' not in patch:
            patch = dict(patch, ha_token=self.value.get('ha_token', ''))
        if body.get('clear_token'):
            patch['ha_token'] = ''
        value = settings.validate({**self.value, **patch})
        if value == self.value and self.error is None:
            return False
        settings.save(value)
        self.pending = True
        self.value = value
        return True
