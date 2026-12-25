"""Summarize within-run paired measurements; no numbers across architectures."""
import json
import statistics as s
import sys
from pathlib import Path

root=Path(sys.argv[1])
rows={}
for p in root.glob("*.jsonl"):
    rows[p.stem]=[json.loads(x) for x in p.read_text().splitlines() if x.strip()]

def pss(row,stage):
    return row.get(stage,{}).get("process",{}).get("Pss")
def anon(row,stage):
    return row.get(stage,{}).get("process",{}).get("Pss_Anon")
def med(x):
    return f"{s.median(x):.2f}" if x else "n/a"
def vals(rs,fn):
    return [v for r in rs if (v:=fn(r)) is not None]
def change(r):
    a,b=pss(r,"warm"),pss(r,"after_trim")
    return a-b if a is not None and b is not None else None
def latency(r):
    return s.median([t["seconds"] for t in r["turns"][1:]]) if len(r["turns"])>1 else None
def ttfa(r):
    vs=[t["first_seconds"] for t in r["turns"][1:] if t.get("first_seconds") is not None]
    return s.median(vs) if vs else None
def effect(r):
    return [(x["handled"],x["follow"],x["reply"],x["changes"]) for x in r["turns"]]
fail=False
for suite in ("llm","alisa","stt","edge-volume"):
    print(f"\n## {suite}\n")
    rs=rows.get(suite,[])
    if not rs:
        print("No results (setup or test failed)."); fail=True; continue
    base={r.get("repeat"):r for r in rs if r["variant"]=="baseline" and not r["error"]}
    print("| Variant | Successful runs | Ready PSS MiB | Warm PSS MiB | Warm anon MiB | Load s | Median warm turn s | Median TTFA s | Trim Δ MiB | Checks |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for v in dict.fromkeys(r["variant"] for r in rs):
        group=[r for r in rs if r["variant"]==v]
        ok=[r for r in group if not r["error"]]
        checks=[]
        for r in ok:
            b=base.get(r.get("repeat"))
            if suite=="llm":
                checks.append("first2="+str(all(x["expected_ok"] for x in r["turns"][:2])))
                if b:
                    checks.append("exact replies/effects="+str(effect(r)==effect(b)))
            elif suite=="alisa":
                if b: checks.append("normalization="+str(r["normalizer"]==b["normalizer"]))
                if v.startswith("no-"): checks.append("targeted="+str(bool(r["prepack_paths"])))
                if v=="lazy": checks.append("Silero calls="+str(len(r["silero_load_seconds"])))
            elif suite=="stt": checks.append("trim transcripts="+str(r["transcripts_equal"]))
            else:
                checks.append("RMS gain="+med([100*(t["rms_after"]/t["rms_before"]-1) for t in r["turns"]])+"%")
        print("| "+ " | ".join([v,f"{len(ok)}/{len(group)}",med(vals(ok,lambda r:pss(r,"ready"))),
            med(vals(ok,lambda r:pss(r,"warm"))),med(vals(ok,lambda r:anon(r,"warm"))),
            med(vals(ok,lambda r:r.get("start_seconds"))),med(vals(ok,latency)),
            med(vals(ok,ttfa)),med(vals(ok,change)),", ".join(checks) or "n/a"])+" |")
        for r in group:
            if r["error"]:
                print(f"<!-- {v}: {r['error']} -->")
                if v=="baseline" or suite=="stt": fail=True
    if suite in ("llm","alisa") and len(base)!=2: fail=True
print("\nMemory is native process only for LLM/GigaEdge; Python engine process for Alisa/STT. File-backed pages may stay resident. Tests use synthetic voice/virtual house; no claim of real-world accuracy. Native gain is simulated from the same existing PCM, not a rebuilt bridge.\n")
sys.exit(int(fail))
