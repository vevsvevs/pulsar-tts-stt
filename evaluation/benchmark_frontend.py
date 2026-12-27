#!/usr/bin/env python3
"""Measure a real, independent Wyoming worker in an offline test container."""
import argparse
import asyncio
import json
import math
import platform
import statistics
import time
import urllib.request
from array import array
from pathlib import Path

from wyoming_tts import synthesize

TRACE = Path("/tmp/pulsar-frontend-trace.jsonl")
ALISA = "ru_RU-alisa-medium"


def status():
    with urllib.request.urlopen("http://127.0.0.1:8099/api/status", timeout=5) as r:
        result = json.load(r)
    row = next(m for m in result["components"] if m["name"] == "tts")
    alisa = next(m for m in row["models"] if m["model_family"] == "Alisa")
    return {"pss": alisa["pss_bytes"], "rss": alisa["rss_bytes"],
            "pss_anon": alisa["pss_anon_bytes"], "pss_file": alisa["pss_file_bytes"],
            "processes": alisa["process_count"], "pid": alisa["pid"],
            "startup": alisa["startup_seconds"], "state": alisa["state"],
            "container_working_set": result["container"]["working_set_bytes"]}


async def sample_until(stopped, samples):
    while not stopped.is_set():
        samples.append(await asyncio.to_thread(status))
        try:
            await asyncio.wait_for(stopped.wait(), timeout=0.25)
        except TimeoutError:
            pass


def percentile(values, p):
    values = sorted(values)
    return values[max(0, math.ceil(len(values) * p) - 1)]


async def run(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    cases = json.loads(Path(__file__).with_name("frontend_cases.json").read_text())
    rows, samples = [], []
    cold = status()
    assert cold["pid"] is None and cold["startup"] is None, cold
    stopped = asyncio.Event()
    sampler = asyncio.create_task(sample_until(stopped, samples))
    try:
        for i, case in enumerate(cases):
            offset = TRACE.stat().st_size if TRACE.exists() else 0
            result = await synthesize("127.0.0.1", 10200, case["text"], ALISA, timeout=180)
            assert result.rate == 22050 and result.width == 2 and result.channels == 1
            pcm = array("h", result.audio)
            assert len(pcm) and max(abs(x) for x in pcm) > 400, case["id"]
            trace = TRACE.read_bytes()[offset:].decode("utf-8").splitlines()
            prepared = [json.loads(line) for line in trace]
            assert prepared, case["id"]
            row = dict(id=case["id"], text=case["text"], focus=case["focus"],
                       prepared=prepared, ttfa=result.ttfa, elapsed=result.elapsed,
                       audio_seconds=result.duration, rtf=result.rtf,
                       peak=max(abs(x) for x in pcm),
                       clipped=sum(abs(x) >= 32767 for x in pcm) / len(pcm))
            if i == 0:
                row["model_startup"] = status()["startup"]
                assert row["model_startup"] is not None, "lazy model readiness was not measured"
            rows.append(row)
            if args.wav:
                result.write_wav(str(out / (case["id"] + ".wav")))
            # Machine readable, also visible in the ordinary CI log.
            print("FRONTEND_CASE", json.dumps(row, ensure_ascii=False), flush=True)
        await asyncio.sleep(7)  # idle trim (5s) completed, models still resident
        settled = status()
    finally:
        stopped.set()
        await sampler
    warm = rows[1:]
    ps = [s["pss"] for s in samples if s["pss"] is not None]
    summary = dict(variant=args.variant, trial=args.trial, platform=platform.machine(),
                   cold_first_audio_s=rows[0]["ttfa"], model_startup_s=rows[0]["model_startup"],
                   warm_ttfa_median_s=statistics.median(r["ttfa"] for r in warm),
                   warm_ttfa_p95_s=percentile([r["ttfa"] for r in warm], .95),
                   warm_rtf_median=statistics.median(r["rtf"] for r in warm),
                   warm_elapsed_sum_s=sum(r["elapsed"] for r in warm),
                   settled_pss_bytes=settled["pss"], settled_rss_bytes=settled["rss"],
                   settled_anon_bytes=settled["pss_anon"], settled_file_bytes=settled["pss_file"],
                   settled_processes=settled["processes"],
                   sampled_peak_pss_bytes=max(ps) if ps else None,
                   peak_is_sampled=True, samples=len(samples))
    (out / "metrics.json").write_text(json.dumps({"summary": summary, "cases": rows,
        "samples": samples}, ensure_ascii=False, indent=2))
    print("FRONTEND_SUMMARY", json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", choices=("legacy", "gigaedge"), required=True)
    ap.add_argument("--trial", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--wav", action="store_true")
    asyncio.run(run(ap.parse_args()))
