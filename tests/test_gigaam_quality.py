import unittest
from gigaam_quality import check_results, distance, words


class SpeechGate(unittest.TestCase):
    def test_distance(self):
        self.assertEqual(distance(words('Включи, пожалуйста, свет!'), words('Включи свет.')), 1)

    def test_accuracy_gate(self):
        examples = ['Включи свет в комнате'] * 10
        quality = check_results(examples, examples, examples)
        self.assertEqual(quality['previous_wer'], 0)
        self.assertEqual(quality['candidate_wer'], 0)
        with self.assertRaises(ValueError):
            check_results(examples, examples, ['ошибка'] * 10)
        with self.assertRaises(ValueError):
            check_results(examples[:1], examples[:1], examples[:1])


if __name__ == '__main__':
    unittest.main()
