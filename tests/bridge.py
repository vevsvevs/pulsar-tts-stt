# SPDX-License-Identifier: GPL-3.0-or-later
# Адаптация теста Piper из коммита e606ab8d1488841be651507fc1717c52021f91df.
import sys
import unittest


class BridgeTest(unittest.TestCase):
    def test_get_phonemes_does_not_leak_clauses(self):
        try:
            from piper_tts import espeakbridge
            from piper_tts.phonemize_espeak import EspeakPhonemizer
        except ModuleNotFoundError:
            from piper import espeakbridge
            from piper.phonemize_espeak import EspeakPhonemizer

        EspeakPhonemizer()
        espeakbridge.set_voice("en-us")

        clauses = espeakbridge.get_phonemes("Hello, world. Is this a test? Yes!")
        self.assertGreater(len(clauses), 1)

        # Эталон удерживается списком и локальной переменной, как и кортеж моста.
        for clause in clauses:
            baseline_list = [(clause[0], clause[1], clause[2])]
            baseline = baseline_list[0]
            self.assertEqual(sys.getrefcount(clause), sys.getrefcount(baseline))


if __name__ == "__main__":
    unittest.main()
