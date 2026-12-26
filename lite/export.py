"""Build the two FP32 graphs from the pinned Silero Stress 1.5 package."""

import ast
import importlib
import pickle
import sqlite3
import sys
import zipfile
from pathlib import Path

import numpy as np
import onnx
import silero_stress
from onnx import helper as h
from onnx import numpy_helper

out = Path(sys.argv[1]).resolve()
out.mkdir(exist_ok=True, parents=True)


class Graph:
    def __init__(self, module):
        self.state = {k: v.detach().numpy() for k, v in module.state_dict().items()}
        self.nodes = []
        self.params = []

    def op(self, kind, *args, **kw):
        inputs = []
        for arg in args:
            if isinstance(arg, str):
                inputs.append(arg)
            else:
                name = f"param{len(self.params)}"
                self.params.append(numpy_helper.from_array(np.asarray(arg), name))
                inputs.append(name)
        name = f"node{len(self.nodes)}"
        self.nodes.append(h.make_node(kind, inputs, [name], **kw))
        return name

    def linear(self, x, p):
        return self.op(
            "Add", self.op("MatMul", x, self.state[p + ".weight"].T), self.state[p + ".bias"]
        )

    def norm(self, x, p):
        return self.op(
            "LayerNormalization",
            x,
            self.state[p + ".weight"],
            self.state[p + ".bias"],
            epsilon=1e-12,
        )

    def save(self, name, inputs, outputs):
        def info(items):
            return [
                h.make_tensor_value_info(k, onnx.TensorProto.FLOAT, v) for k, v in items.items()
            ]

        graph = h.make_graph(self.nodes, name, info(inputs), info(outputs), self.params)
        model = h.make_model(graph, ir_version=10, opset_imports=[h.make_opsetid("", 20)])
        onnx.checker.check_model(model)
        onnx.save(model, out / (name + ".onnx"))


def accent(module):
    g = Graph(module)
    np.save(out / "grams.npy", g.state["embedding.weight"])
    outputs = {}
    for head, size in [("stress_clf", 10), ("yo_clf", 7)]:
        x = "means"
        for i in [0, 2, 4, 6]:
            x = g.linear(x, f"{head}.{i}")
            if i != 6:
                x = g.op("Relu", x)
        outputs[g.op("Softmax", x, axis=1)] = ["words", size]
    g.save("accent", {"means": ["words", 16]}, outputs)


def context(module):
    g = Graph(module)
    op = g.op
    p = "bert.embeddings."
    for short, key in [("words", "word"), ("positions", "position"), ("types", "token_type")]:
        np.save(out / (short + ".npy"), g.state[p + key + "_embeddings.weight"])
    x = g.norm("inputs", p + "LayerNorm")
    # Batch one. Padding is retained because Silero does not mask pad tokens.
    for i in range(len(list(module.bert.encoder.layer.children()))):
        p = f"bert.encoder.layer.{i}."

        def project(key, perm, x=x, p=p):
            t = g.linear(x, p + "attention.self." + key)
            return op("Transpose", op("Reshape", t, [-1, 12, 26]), perm=perm)

        q = project("query", [1, 0, 2])
        k = project("key", [1, 2, 0])
        v = project("value", [1, 0, 2])
        scores = op("Div", op("MatMul", q, k), np.float32(26**0.5))
        heads = op("MatMul", op("Softmax", scores, axis=-1), v)
        merged = op("Reshape", op("Transpose", heads, perm=[1, 0, 2]), [-1, 312])
        y = g.linear(merged, p + "attention.output.dense")
        x = g.norm(op("Add", y, x), p + "attention.output.LayerNorm")
        y = op("Gelu", g.linear(x, p + "intermediate.dense"))
        x = g.norm(op("Add", g.linear(y, p + "output.dense"), x), p + "output.LayerNorm")
    features = op("MatMul", "pool", x)
    hidden = op("Relu", g.linear(op("Reshape", features, [1, 624]), "homo_clf.0"))
    score = op("Sigmoid", g.linear(hidden, "homo_clf.3"))
    g.save("context", {"inputs": ["seq", 312], "pool": [2, "seq"]}, {score: [1, 1]})


def frontend():
    # Keep packaged Python rules verbatim except for tensor call sites.
    with zipfile.ZipFile(Path(silero_stress.__file__).parent / "data/accentor.pt") as z:
        roots=[n[:-len("models/model.py")] for n in z.namelist()
               if n.endswith("/models/model.py") and "/.data/" not in n]
        if len(roots)!=1: raise ValueError("Silero package layout changed")
        root=roots[0]
        parts = ["import re, collections, unicodedata, json, os"]
        for file in [
            "custom_tokenizers/bert_tokenizer",
            "models/homosolver",
            "models/accentor",
            "models/model",
        ]:
            tree = ast.parse(z.read(root + file + ".py"))
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    node.body = [
                        f
                        for f in node.body
                        if f.name not in {"to", "_load_model", "_loadmodel", "_get_model_preds"}
                    ]
                    parts.append(ast.unparse(node))
                elif isinstance(node, ast.FunctionDef) and node.name in (
                    "capitalize_stress",
                    "decapitalize_stress",
                ):
                    parts.append(ast.unparse(node))
    src = "\n".join(parts)
    a = src.index("bert_ids = torch.tensor")
    b = src.index("batch_starts.append", a)
    src = (
        src[:a]
        + """bert_ids = self.tokenizer(raw_mark)
                homo_start = bert_ids.index(self.tokenizer.homo_start_id)
                homo_end = bert_ids.index(self.tokenizer.homo_end_id)
                """
        + src[b:]
    )
    a = src.index("batch_sents = torch.")
    b = src.index("regex_idx =", a)
    src = (
        src[:a]
        + """homosolver_preds = self.model(batch_sents, batch_starts, batch_ends, self.tokenizer.pad_token_id)
        """
        + src[b:]
    )
    src = src.replace("pred.int().item()", "int(pred)")
    assert "torch." not in src
    (out / "frontend.py").write_text(src)
    sys.path.insert(0, str(out))
    importlib.invalidate_caches()
    import frontend as front

    return front


a = silero_stress.load_accentor()
accent(a.accentor.model)
context(a.homosolver.model)
t = a.homosolver.tokenizer
with sqlite3.connect(out / "lookup.db") as db:
    for name, rows in [("grams", a.accentor.model.embedding.ngram_dict), ("tokens", t.vocab)]:
        db.execute(f"CREATE TABLE {name}(key TEXT PRIMARY KEY, value INTEGER) WITHOUT ROWID")
        db.executemany(f"INSERT INTO {name} VALUES (?,?)", sorted(rows.items()))
front = frontend()
for obj in [a, a.accentor, a.homosolver, t, t.basic_tokenizer, t.wordpiece_tokenizer]:
    obj.__class__ = getattr(front, type(obj).__name__)
del (
    a.homosolver.device,
    a.homosolver.model,
    a.accentor.model,
    t.vocab,
    t.ids_to_tokens,
    t.wordpiece_tokenizer.vocab,
)


# Store independent adapter objects. Models themselves are opened only by the
# selected stage, and the same Accent session serves both heads when requested.
(out / "accent-rules.bin").write_bytes(pickle.dumps(a.accentor, protocol=5))
(out / "homograph-rules.bin").write_bytes(pickle.dumps(a.homosolver, protocol=5))
