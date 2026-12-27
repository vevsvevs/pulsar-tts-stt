"""Expected ready-to-run INT8 graph layouts and paired speech regression checks."""
import re


def variants(generation=4):
    if not isinstance(generation, int) or not 4 <= generation <= 99:
        raise ValueError("Unsupported GigaAM generation")
    c, r = f"v{generation}_ctc", f"v{generation}_rnnt"
    return {
        c: (c, c+"_vocab.txt", (c,)),
        f"v{generation}_e2e_ctc": (c, c+"_e2e_vocab.txt", (c,)),
        r: (r, r+"_vocab.txt", (r+"_encoder", r+"_decoder", r+"_joint")),
        f"v{generation}_e2e_rnnt": (r, r+"_e2e_vocab.txt", (r+"_encoder", r+"_e2e_decoder", r+"_e2e_joint")),
    }


def words(text):
    return re.findall(r'[^\W_]+', text.casefold().replace('ё', 'е'), flags=re.UNICODE)


def distance(left, right):
    row = list(range(len(right) + 1))
    for i, a in enumerate(left, 1):
        new = [i]
        for j, b in enumerate(right, 1):
            new.append(min(row[j] + 1, new[-1] + 1, row[j - 1] + (a != b)))
        row = new
    return row[-1]


def check_results(cases, previous, candidate):
    if len(cases) != len(previous) or len(cases) != len(candidate) or len(cases) < 10:
        raise ValueError('Require at least ten paired reference utterances')
    reference = [words(text) for text in cases]
    total = sum(map(len, reference))
    if total < 40 or any(not item for item in reference):
        raise ValueError('Reference corpus must have at least forty words and no empty utterances')
    before = sum(distance(a, words(b)) for a, b in zip(reference, previous, strict=True))
    after = sum(distance(a, words(b)) for a, b in zip(reference, candidate, strict=True))
    # This is a regression gate on the supplied corpus, not a population WER
    # claim. Reject models with a poor baseline baseline, including broken models.
    if before / total > .25 or after / total > .25 or after - before > max(1, total * .02):
        raise ValueError(f'GigaAM regression failed: baseline={before / total:.2%}, candidate={after / total:.2%}')
    return dict(words=total, utterances=len(cases), previous_wer=before / total, candidate_wer=after / total)
