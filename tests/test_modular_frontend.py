"""Offline profile dispatch tests. The image tests compare real upstream handlers."""
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import diagnostics
from frontend_pipeline import Pipeline
from settings import DEFAULTS


class ProfileDispatch(unittest.TestCase):
    def setUp(self):
        self.mitrokun = self.enterContext(patch('mitrokun_profiles.Mitrokun'))
        self.external = self.mitrokun.return_value
        self.external.prepare.return_value = 'весь профиль'
        self.external.accent.return_value = 'два часа́'
        self.prepare = self.enterContext(patch('gigaedge_models.prepare', return_value=Path('fixture')))
        self.frontend = self.enterContext(patch('experiment_frontend.Frontend'))
        self.native = self.frontend.return_value
        self.native.normalize.return_value = 'про́филь GigaEdge'
        self.native.transform.return_value = 'два часа'

    def pipeline(self, profile, **kwargs):
        config = dict(DEFAULTS, threads=2, frontend_profile=profile)
        pipeline = Pipeline(config, **kwargs)
        self.addCleanup(pipeline.close)
        return pipeline

    def test_default_profile_is_gigaedge(self):
        self.assertEqual(DEFAULTS['frontend_profile'], 'gigaedge')
        pipe = self.pipeline(DEFAULTS['frontend_profile'])
        self.mitrokun.assert_not_called()
        self.assertEqual(pipe.prepare('02:00', giga=True), '02:00')
        self.native.normalize.assert_not_called()
        self.assertEqual(pipe.prepare('02:00'), 'про́филь GigaEdge')
        self.native.normalize.assert_called_once_with('02:00')
        self.frontend.assert_called_once_with(Path('fixture/model'), stages=None, threads=2)

    def test_structured_keeps_raw_numbers_until_sdk(self):
        for profile in ('ruaccent', 'silero'):
            with self.subTest(profile=profile):
                self.mitrokun.reset_mock()
                self.frontend.reset_mock()
                pipe = self.pipeline(profile, route='structured')
                self.mitrokun.assert_called_once_with(profile, 2)
                self.assertEqual(pipe.prepare('02:00'), 'весь профиль')
                self.frontend.assert_not_called()
                preview, times = [], []
                self.assertEqual(pipe.prepare('02:00', times, preview, giga=True), 'два часа́')
                self.assertEqual(preview, ['два часа'.encode()])
                self.assertEqual(len(times), 3)
                self.frontend.assert_called_once_with(Path('fixture/model'), stages='nf', threads=2)
                self.native.transform.assert_called_once_with('02:00', 'N')
                self.external.accent.assert_called_once_with('два часа')
                self.external.prepare.assert_called_once_with('02:00')

    def test_full_mitrokun_route_has_no_external_giga_process(self):
        for profile in ('ruaccent', 'silero'):
            with self.subTest(profile=profile):
                self.mitrokun.reset_mock()
                pipe = self.pipeline(profile)
                self.assertEqual(pipe.prepare('18.5 градусов', giga=True), 'весь профиль')
                self.external.prepare.assert_called_once_with('18.5 градусов', for_vits=True)
                self.external.accent.assert_not_called()
                self.frontend.assert_not_called()

    def test_no_retry_after_failed_transform_then_fresh_process(self):
        for profile, giga, method in (('ruaccent', True, 'transform'), ('gigaedge', False, 'normalize')):
            with self.subTest(profile=profile):
                broken, fresh = Mock(), Mock()
                getattr(broken, method).side_effect = TimeoutError()
                getattr(fresh, method).return_value = 'два часа'
                self.frontend.side_effect = [broken, fresh]
                pipe = self.pipeline(profile, route='structured')
                with self.assertRaises(TimeoutError):
                    pipe.prepare('02:00', giga=giga)
                getattr(broken, method).assert_called_once()
                getattr(fresh, method).assert_not_called()
                broken.close.assert_called_once()
                pipe.prepare('02:00', giga=giga)
                getattr(fresh, method).assert_called_once()

    def test_unknown_route(self):
        with self.assertRaises(ValueError):
            self.pipeline('silero', route='unknown')


class DurationAlerts(unittest.TestCase):
    def test_profile_reported_for_requested_voice(self):
        for profile in ('ruaccent', 'silero', 'gigaedge'):
            with self.subTest(profile=profile):
                trace = diagnostics.Trace('tts')
                trace.frontend = ('silero', profile)
                trace.prepared('02:58', '', '02:58')
                lines = trace.speech_lines({'голос': 'GigaEdge · мужской'}, {})
                label = {'gigaedge': 'GigaEdge SDK', 'ruaccent': 'Mitrokun · RUAccent',
                         'silero': 'Mitrokun · Silero'}[profile]
                self.assertIn('Профиль  ' + label, lines)

    def test_native_digits_skip_only_letter_count_warning(self):
        for text, expected in (('173 в третьей степени — 5 177 717.', False),
                               ('02:58', False), ('Свет выключен.', True)):
            with self.subTest(text=text):
                trace = diagnostics.Trace('tts')
                trace.chars = len(text)
                trace.prepared(text, '', text)
                trace.first = trace.last = trace.started
                trace.audio = 4.94
                trace.stats.update(rate=24000, samples=118560, synth=6., stretch=2.)
                trace.speech_lines({'голос': 'GigaEdge · мужской'}, {})
                self.assertEqual('возможно растягивание' in trace.warnings, expected)
                self.assertIn('синтез медленнее воспроизведения', trace.warnings)

    def test_words_already_expanded_still_checked(self):
        trace = diagnostics.Trace('tts')
        trace.prepared('02:58', '', 'два пятьдесят восемь')
        trace.first = trace.last = trace.started
        trace.audio = 10.
        trace.speech_lines({'голос': 'GigaEdge · женский'}, {})
        self.assertIn('возможно растягивание', trace.warnings)


if __name__ == '__main__':
    unittest.main()
