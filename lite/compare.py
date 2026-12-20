"""Compare both neural paths and the combined Silero output before packaging."""

import sys
from pathlib import Path

import numpy as np
import silero_stress
import torch
from backend import load_accentor

ref = silero_stress.load_accentor()
new = load_accentor()
cases = Path(sys.argv[1]).read_text().splitlines() + [
    "Перед нами старинный замок.",
    "Закрой замок на двери.",
    "Я плачу по счетам.",
    "Я плачу от счастья.",
    "За окном красивые дома.",
    "В лесу растут ели.",
    "Мы ели кашу.",
    "На столе мука.",
    "Это настоящая мука.",
    "Он стоит у окна.",
    "Вода течёт, а часы идут.",
    "Нет сети.",
    "Выехали из села.",
    "Новый атлас мира.",
    "Купи белый атлас.",
    "Сегодня 12.03.2026 в 07:15.",
    "Громкость 25 %, мощность 40 Вт.",
    "Проверь з+амок и зам+ок.",
    "Дорога к дому мне дорога.",
    "Всё ещё дома?",
    "Открой замок, пока я плачу за воду.",
    "МГУ, ул. Ленина, д. 5.",
    "Дома стоят у реки. " * 5,
]
words = sorted(set(" ".join(cases).lower().split()))
a = ref.accentor._get_model_preds(words)
b = new.accentor._get_model_preds(words)
for i in [0, 2]:
    np.testing.assert_allclose(a[i].detach().numpy(), b[i], rtol=1e-4, atol=2e-5)
for s in cases:
    old = ref(s)
    got = new(s)
    assert old == got, (s, old, got)
print(len(cases), "matching phrases,", len(words), "matching token distributions")

# Compare BERT probabilities before thresholding, including padded batches.

ctx = new.homosolver.model
observed = []


class Probe:
    def run(self, outputs, inputs):
        result = original.run(outputs, inputs)
        observed.append(result[0].item())
        return result


original = ctx.net
ctx.net = Probe()
count = 0


def compare_context(sentences, starts, ends, pad):
    global count
    observed.clear()
    preds = ctx(sentences, starts, ends, pad)
    batch = torch.nn.utils.rnn.pad_sequence(
        [torch.tensor(ids) for ids in sentences], batch_first=True, padding_value=pad
    )
    scores = ref.homosolver.model(batch, torch.tensor(starts), torch.tensor(ends))
    expected = torch.sigmoid(scores).flatten().detach().numpy()
    np.testing.assert_allclose(observed, expected, rtol=2e-4, atol=2e-5)
    count += len(observed)
    return preds


new.homosolver.model = compare_context
for s in cases:
    assert new(s) == ref(s)
assert count > 0
print(count, "matching context probabilities")
