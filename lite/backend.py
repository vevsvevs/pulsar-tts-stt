"""CPU inference for the bundled Russian frontend. No external model paths."""

import pickle
import sqlite3
from functools import lru_cache
from pathlib import Path

import numpy as np
import onnxruntime as ort

ROOT = Path(__file__).resolve().parent


class Lookup:
    def __init__(self, db, table):
        self.db = db
        self.sql = f"SELECT value FROM {table} WHERE key=?"

    @lru_cache(maxsize=4096)  # noqa: B019 - two process-wide tables
    def get(self, key, default=None):
        row = self.db.execute(self.sql, (key,)).fetchone()
        return row[0] if row else default

    def __contains__(self, key):
        return self.get(key) is not None


def session(name):
    opt = ort.SessionOptions()
    opt.enable_cpu_mem_arena = False
    opt.enable_mem_pattern = False
    opt.intra_op_num_threads = 1
    opt.inter_op_num_threads = 1
    return ort.InferenceSession(
        str(ROOT / (name + ".onnx")), sess_options=opt, providers=["CPUExecutionProvider"]
    )


def table(name):
    return np.load(ROOT / (name + ".npy"), mmap_mode="r")


class Context:
    def __init__(self):
        self.words = table("words")
        self.positions = table("positions")
        self.types = table("types")
        self.net = session("context")

    def __call__(self, sents, starts, ends, pad):
        n = max(map(len, sents))
        preds = []
        for ids, start, end in zip(sents, starts, ends):
            x = self.words[ids + [pad] * (n - len(ids))]
            x += self.types[0]
            x += self.positions[:n]
            pool = np.zeros((2, n), dtype=np.float32)
            pool[0, start] = 1
            pool[1, start + 1 : end] = 1 / (end - start - 1)
            (score,) = self.net.run(None, {"inputs": x, "pool": pool})
            preds.append(score.item() > 0.5)
        return preds


class Accent:
    def __init__(self, db):
        self.idx = Lookup(db, "grams")
        self.emb = table("grams")
        self.net = session("accent")
        self.longest = db.execute("SELECT max(length(key)) FROM grams").fetchone()[0]

    def mean(self, word):
        s = "<" + word + ">"
        ids = [
            i
            for n in range(1, min(self.longest, len(s)) + 1)
            for j in range(len(s) - n + 1)
            if (i := self.idx.get(s[j : j + n])) is not None
        ]
        if not word and "" in self.idx:
            ids.append(self.idx.get(""))
        return self.emb[ids or [self.idx.get("UNK")]].mean(axis=0)

    def __call__(self, words):
        stress, yo = self.net.run(None, {"means": np.stack([self.mean(w) for w in words])})
        return stress, stress.argmax(1), yo, yo.argmax(1)


@lru_cache(maxsize=1)
def load_accentor(lang="ru"):
    if lang != "ru":
        raise ValueError(lang)
    db = sqlite3.connect(f"file:{ROOT}/lookup.db?immutable=1", uri=True, check_same_thread=False)
    db.execute("PRAGMA cache_size=-512")
    # Only the read-only, build-generated image resource, never Supervisor data.
    a = pickle.loads((ROOT / "rules.bin").read_bytes())
    t = a.homosolver.tokenizer
    t.vocab = t.wordpiece_tokenizer.vocab = Lookup(db, "tokens")
    a.homosolver.model = Context()
    a.accentor._get_model_preds = Accent(db)
    return a
