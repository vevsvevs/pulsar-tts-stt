"""Exercise the log gate without Docker or model downloads."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/check-logs.sh'
MODE = 'Активный режим звука [Оригинал] · потоков 1\n'
READY = 'SHARED_FRONTEND_READY\n'


class RuntimeLogsTests(unittest.TestCase):
    def check_logs(self, lines, *args):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / 'container.log'
            log.write_text(lines, encoding='utf-8')
            docker = root / 'docker'
            docker.write_text('#!/bin/sh\n[ "$1" = logs ] && [ "$2" = test-container ] || exit 2\ncat "$PULSAR_TEST_LOG"\n')
            docker.chmod(0o755)
            env = dict(os.environ, PATH=f'{root}:{os.environ["PATH"]}',
                       TMPDIR=str(root), PULSAR_TEST_LOG=str(log))
            return subprocess.run(['bash', str(SCRIPT), 'test-container', *args], env=env,
                                  text=True, capture_output=True, check=False)

    def test_stt_only_rejects_errors_without_requiring_tts(self):
        self.assertEqual(self.check_logs("ready", "--stt-only").returncode, 0)
        self.assertNotEqual(self.check_logs("ERROR: test", "--stt-only").returncode, 0)

    def test_shared_frontend_ready(self):
        result = self.check_logs(MODE + READY + 'INFO:wyoming_piper.__main__:Automatic stress is disabled.\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Runtime log OK', result.stdout)

    def test_old_silero_message_does_not_replace_shared_readiness(self):
        result = self.check_logs(MODE + 'Silero Stress model loaded successfully\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SHARED_FRONTEND_READY', result.stdout)

    def test_missing_sound_mode(self):
        result = self.check_logs(READY)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('подтверждение режима звука', result.stdout)

    def test_errors_fail_even_after_readiness(self):
        for error in ('ERROR:pulsar.gateway:tts worker', 'RuntimeWarning: example',
                      'Pulsar TTS/STT · общий конвейер не готов; повтор при обращении'):
            with self.subTest(error=error):
                result = self.check_logs(MODE + READY + error + '\n')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stdout)


if __name__ == '__main__':
    unittest.main()
