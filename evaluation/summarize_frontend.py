#!/usr/bin/env python3
"""Summarize measured trials and prepare a randomized listening pack."""
import hashlib
import json
import shutil
import statistics
import sys
from pathlib import Path

root = Path(sys.argv[1])
trials = [json.loads(p.read_text()) for p in sorted(root.glob("trial-*/metrics.json"))]
assert len(trials) == 4 and [sum(t["summary"]["variant"] == v for t in trials)
                              for v in ("legacy", "gigaedge")] == [2, 2]
keys = ["model_startup_s", "cold_first_audio_s", "warm_ttfa_median_s", "warm_ttfa_p95_s",
        "warm_rtf_median", "warm_elapsed_sum_s", "settled_pss_bytes", "sampled_peak_pss_bytes"]
results = {}
for variant in ("legacy", "gigaedge"):
    chosen = [t["summary"] for t in trials if t["summary"]["variant"] == variant]
    results[variant] = {k: statistics.median(x[k] for x in chosen) for k in keys
                        if all(x[k] is not None for x in chosen)}
    wavdir = next(p.parent for p in root.glob("trial-*/metrics.json")
                  if json.loads(p.read_text())["summary"]["variant"] == variant
                  and (p.parent / "home.wav").is_file())
    results[variant]["wav_dir"] = wavdir.name
root.joinpath("summary.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))
print("FRONTEND_COMPARISON", json.dumps(results), flush=True)

# The A/B files contain matching prompts with concealed order. The key is
# separate; no claim that ASR similarity measures stress/naturalness.
blind = root / "blind"
blind.mkdir(exist_ok=True)
legacy = root / results["legacy"]["wav_dir"]
gigaedge = root / results["gigaedge"]["wav_dir"]
mapping = []
for case in json.loads(Path(__file__).with_name("frontend_cases.json").read_text()):
    k = case["id"]
    order = ("legacy", "gigaedge") if hashlib.sha256(k.encode()).digest()[0] % 2 else ("gigaedge", "legacy")
    for letter, variant in zip("AB", order):
        shutil.copyfile((legacy if variant == "legacy" else gigaedge) / (k + ".wav"),
                        blind / (k + "-" + letter + ".wav"))
    mapping.append(dict(id=k, text=case["text"], focus=case["focus"], A=order[0], B=order[1]))
blind.joinpath("listening-form.json").write_text(json.dumps(
    [{**{k: row[k] for k in ("id", "text", "focus")}, "preferred": "", "notes": ""}
     for row in mapping], ensure_ascii=False, indent=2))
root.joinpath("blind-key.json").write_text(json.dumps(mapping, ensure_ascii=False, indent=2))
