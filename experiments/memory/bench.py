"""One-off rc6 A/B measurements. No release actions or real Home Assistant."""
import asyncio
import copy
import ctypes
import json
import math
import os
import re
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import wave
from array import array
from pathlib import Path

OUT = Path("/results")
MIB = 1024**2
STAGES = ("Rss", "Pss", "Pss_Anon", "Pss_File", "Pss_Shmem", "Private_Dirty", "Private_Clean", "SwapPss")
PHRASES = ["Привет!", "Доброе утро!", "Готово.", "Свет включён.",
           "Все уже дома.", "Закрой двери.", "В среду ожидается дождь.",
           "Доллар стоит девяносто рублей.", "Батарейка села.",
           "Проверь состояние сети.", "Включи Spotify и найди обзор OpenAI.",
           "Температура воздуха двадцать один градус.",
           "Сегодня очень хорошая погода. " * 8]
TRIM = ctypes.CDLL(None).malloc_trim
TRIM.argtypes = [ctypes.c_size_t]
TRIM.restype = ctypes.c_int


def mem(pid):
    fields = {}
    for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
        key, _, val = line.partition(":")
        if key in STAGES:
            fields[key] = round(int(val.split()[0]) / 1024, 3)
    return fields


def snap(pid):
    # Separate process PSS from cgroup usage (both measures are informative).
    from memory import container
    c = container()
    return {"process": mem(pid), "cgroup_mib": {k: round(v/MIB, 3) for k,v in c.items()
              if k in ("usage_bytes", "anonymous_bytes", "file_bytes", "working_set_bytes") and isinstance(v,int)}}


def emit(row):
    print("BENCH " + json.dumps(row, ensure_ascii=False), flush=True)
    target = OUT / (row["suite"] + ".jsonl")
    with target.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def trim():
    t = time.perf_counter()
    changed = TRIM(0)
    return {"returned": changed, "seconds": time.perf_counter()-t}


def setup():
    import boot
    from gigaedge_models import prepare
    boot.install()
    prepare("function_calling")
    prepare("tts")
    import gigaam
    # Keep one representative CTC and one RNN-T in independent verified stores.
    for key in ("v3_ctc", "v4_e2e_rnnt"):
        gigaam.prepare(key, True, root=Path("/data/bench-stt")/key)


def modify_graph(text, variant):
    if variant != "baseline":
        text, count = re.subn(r"(?m)^(\s*use_mmap:\s*)false\s*$", r"\g<1>true", text)
        assert count == 1, "unexpected model mmap setting"
    assert re.search(r"(?m)^\s*mtp_draft_max:\s*3\s*$", text), "keep MTP enabled"
    if variant == "mmap-q8":
        assert "kv_cache_type:" not in text
        text, count = re.subn(r"(?m)^( +)use_mlock:.*$", r"\g<0>\n\g<1>kv_cache_type: q8_0", text)
        assert count == 1
    if variant == "mmap-swa":
        text, count = re.subn(r"(?m)^(\s*swa_full:\s*)true\s*$", r"\g<1>false", text)
        assert count == 1
    return text


async def llm(variant, rep):
    from gigaedge_conversation import Backend
    from gigaedge_native import Bridge
    from virtual_ha import VirtualAPI
    Bridge.diagnostics = True
    folder = Path("/data/gigaedge/function_calling")
    api = VirtualAPI()
    with tempfile.TemporaryDirectory() as work:
        model = Path(work)
        (model/"model").mkdir()
        (model/"meta.json").write_bytes((folder/"meta.json").read_bytes())
        (model/"model/config.yaml").write_text(modify_graph((folder/"model/config.yaml").read_text(), variant))
        (model/"model/function_calling.gguf").symlink_to(folder/"model/function_calling.gguf")
        backend = Backend(model, 2, api=api)
        row = dict(suite="llm", variant=variant, repeat=rep, error=None, turns=[])
        try:
            t = time.perf_counter()
            await backend.open()
            row["start_seconds"] = time.perf_counter()-t
            pid = backend.bridge.process.pid
            row["ready"] = snap(pid)
            # Known assertions from production tests plus repeated context, complex
            # and multi-device requests. Record every state, not just text.
            cases = [
              ("Включи свет.", "one", "voice-bath", "light_2", True),
              ("Выключи свет в ванной.", "two", "voice-other", "light_2", False),
              ("Включи свет в спальне.", "two", "voice-other", "light_3", True),
              ("Выключи свет в спальне.", "two", "voice-other", "light_3", False),
              ("Включи свет в ванной и в спальне.", "three", "voice-other", None, None),
              ("Какая температура в спальне?", "three", "voice-other", None, None),
              ("Выключи свет в ванной и в спальне.", "three", "voice-other", None, None),
            ]
            for question, ident, device, key, expected in cases:
                before = copy.deepcopy(api.house.values)
                t = time.perf_counter()
                reply = await backend.ask(question, {"conversation_id":ident,"device_id":device})
                elapsed = time.perf_counter()-t
                after = copy.deepcopy(api.house.values)
                changed = {k:v for k,v in after.items() if before.get(k)!=v}
                # First two commands are the shipped tested contract. Later
                # commands are paired against the baseline, not assumed perfect.
                okay = reply.handled and (key is None or after.get(key,{}).get("on_off")==expected)
                row["turns"].append(dict(text=question, seconds=elapsed, handled=reply.handled,
                    follow=reply.continue_conversation, reply=reply.text, changes=changed, expected_ok=okay))
                if backend.bridge.process.pid != pid:
                    raise RuntimeError("native process restarted")
            await asyncio.sleep(.2)
            row["warm"] = snap(pid)
        except Exception as exc:
            row["error"] = repr(exc)
        finally:
            await backend.close()
            emit(row)


def alisa_server(variant, port):
    # The published image, same handler and normalizers. Instrument only in
    # this test subprocess; the output follows the normal Wyoming path.
    import onnxruntime as ort
    import silero_stress as stress
    if variant in ("no-piper-prepack", "no-stress-prepack"):
        base = ort.InferenceSession
        class Instrumented(base):
            def __init__(self, path_or_bytes, sess_options=None, *args, **kwargs):
                path = str(path_or_bytes) if isinstance(path_or_bytes,(str,Path)) else ""
                target = path.startswith("/voice/") if variant == "no-piper-prepack" else path.startswith("/opt/stress/")
                if target:
                    sess_options = sess_options or ort.SessionOptions()
                    sess_options.add_session_config_entry("session.disable_prepacking","1")
                    print("DISABLE_PREPACK", path, flush=True)
                super().__init__(path_or_bytes, sess_options, *args, **kwargs)
        ort.InferenceSession = Instrumented
    base_load = stress.load_accentor
    def load(*args, **kwargs):
        t = time.perf_counter()
        obj = base_load(*args, **kwargs)
        print("SILERO_LOAD", time.perf_counter()-t, flush=True)
        return obj
    if variant == "lazy":
        class Lazy:
            obj = None
            def __call__(self, *args, **kwargs):
                if self.obj is None:
                    self.obj = load()
                return self.obj(*args, **kwargs)
        stress.load_accentor = lambda *a, **k: Lazy()
    else:
        stress.load_accentor = load
    # Exact preprocessor outputs can be compared irrespective of stochastic VITS.
    from wyoming_piper import handler
    func = handler.preprocess_text_for_stress
    def preprocess(*a, **k):
        result = func(*a, **k)
        print("NORMALIZED " + json.dumps(result,ensure_ascii=False), flush=True)
        return result
    handler.preprocess_text_for_stress = preprocess
    def release(_sig, _frame):
        result = trim()
        print("TRIM " + json.dumps(result), flush=True)
    signal.signal(signal.SIGUSR1, release)
    import run
    run.main(uri=f"tcp://127.0.0.1:{port}")


async def tts_request(port, text):
    from wyoming.client import AsyncTcpClient
    from wyoming.tts import Synthesize
    from wyoming.audio import AudioStart, AudioChunk, AudioStop
    from wyoming.error import Error
    t = time.perf_counter()
    first = None
    audio = bytearray()
    async with AsyncTcpClient("127.0.0.1",port) as client:
        await client.write_event(Synthesize(text=text).event())
        async with asyncio.timeout(90):
            while True:
                event = await client.read_event()
                if event is None or Error.is_type(event.type):
                    raise RuntimeError(f"bad synthesis event {event}")
                if AudioStart.is_type(event.type):
                    assert AudioStart.from_event(event).rate == 22050
                if AudioChunk.is_type(event.type):
                    if first is None:
                        first = time.perf_counter()-t
                    audio.extend(event.payload)
                if AudioStop.is_type(event.type):
                    break
    data = array("h",audio)
    assert data and any(data)
    if sys.byteorder != "little":
        data.byteswap()
    return dict(first_seconds=first, seconds=time.perf_counter()-t, audio_seconds=len(data)/22050,
                peak=max(map(abs,data)), rms=math.sqrt(sum(x*x for x in data)/len(data))), bytes(audio)


async def alisa(variant, rep):
    port = 19876
    env = dict(os.environ, TTS_THREADS="1")
    row = dict(suite="alisa",variant=variant,repeat=rep,error=None,turns=[])
    with tempfile.TemporaryFile(mode="w+b") as logs:
        started = time.perf_counter()
        proc = subprocess.Popen([sys.executable,__file__,"alisa-server",variant,str(port)],
                                stdout=logs,stderr=subprocess.STDOUT,env=env)
        try:
            for _ in range(1200):
                if proc.poll() is not None:
                    raise RuntimeError("server exited")
                try:
                    with socket.create_connection(("127.0.0.1",port),.1): pass
                    break
                except OSError:
                    await asyncio.sleep(.05)
            else:
                raise TimeoutError("server start")
            await asyncio.sleep(.2)
            row["start_seconds"] = time.perf_counter()-started
            row["ready"] = snap(proc.pid)
            for i,phrase in enumerate(PHRASES):
                result,audio = await tts_request(port,phrase)
                row["turns"].append(dict(index=i,text=phrase,**result))
                if i in (0,3,4,8,len(PHRASES)-1):
                    await asyncio.sleep(.1)
                    row["turns"][-1]["memory"] = snap(proc.pid)
                # Same real speech source for both ASR runs; no ASR conclusions
                # about real recordings are claimed from this synthetic corpus.
                if variant == "baseline" and rep == 0 and i in (4,5,6,9,10,11):
                    with wave.open(str(OUT/f"speech-{i}.wav"),"wb") as file:
                        file.setnchannels(1); file.setsampwidth(2); file.setframerate(22050)
                        file.writeframes(audio)
            await asyncio.sleep(.3)
            row["warm"] = snap(proc.pid)
            proc.send_signal(signal.SIGUSR1)
            await asyncio.sleep(.3)
            row["after_trim"] = snap(proc.pid)
            row["after_trim_turn"],_ = await tts_request(port, PHRASES[4])
        except Exception as exc:
            row["error"] = repr(exc)
        finally:
            proc.terminate()
            try: proc.wait(timeout=10)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait()
            logs.seek(0)
            output = logs.read().decode(errors="replace")
            row["normalizer"] = [json.loads(x[11:]) for x in output.splitlines() if x.startswith("NORMALIZED ")]
            row["silero_load_seconds"] = [float(x.split()[1]) for x in output.splitlines() if x.startswith("SILERO_LOAD ")]
            row["prepack_paths"] = [x[16:] for x in output.splitlines() if x.startswith("DISABLE_PREPACK ")]
            row["trim_log"] = [json.loads(x[5:]) for x in output.splitlines() if x.startswith("TRIM ")]
            if row["error"]: print(output[-15000:],flush=True)
            emit(row)


async def stt(key):
    import gigaam
    import numpy as np
    from recognition import Engine
    row = dict(suite="stt",variant=key,error=None,turns=[])
    try:
        label = next(k for k,v in gigaam.MODELS.items() if v==key)
        folder = Path("/data/bench-stt")/key/key
        engine = Engine(label,folder,2,0)
        row["before"] = snap(os.getpid())
        t = time.perf_counter(); await engine.worker(engine.load)
        row["start_seconds"] = time.perf_counter()-t
        row["ready"] = snap(os.getpid())
        corpus = []
        for path in sorted(OUT.glob("speech-*.wav")):
            with wave.open(str(path)) as f:
                x = np.frombuffer(f.readframes(f.getnframes()),dtype="<i2")
                pcm = np.interp(np.arange(0,len(x),f.getframerate()/16000),np.arange(len(x)),x).astype("<i2").tobytes()
                corpus.append(pcm)
        assert len(corpus)>=4, "Alisa test must produce common corpus"
        for pcm in corpus:
            t=time.perf_counter(); result=await engine.recognize(pcm)
            row["turns"].append(dict(text=result,seconds=time.perf_counter()-t))
        t=time.perf_counter(); await engine.recognize(b"".join(corpus))
        row["long_seconds"]=time.perf_counter()-t
        row["warm"]=snap(os.getpid())
        row["trim"]=trim(); row["after_trim"]=snap(os.getpid())
        row["after_trim_turns"]=[]
        for pcm in corpus:
            t=time.perf_counter(); result=await engine.recognize(pcm)
            row["after_trim_turns"].append(dict(text=result,seconds=time.perf_counter()-t))
        row["transcripts_equal"]=[x["text"] for x in row["turns"]]==[x["text"] for x in row["after_trim_turns"]]
    except Exception as exc:
        row["error"]=repr(exc)
    finally:
        emit(row)


async def edge(variant):
    from gigaedge_tts import Engine
    row = dict(suite="edge-volume",variant=variant,error=None,turns=[])
    engine = Engine(Path("/data/gigaedge/tts/model"),2,"GigaEdge · женский")
    try:
        await engine.bridge.open()
        row["ready"]=snap(engine.bridge.process.pid)
        for speaker in (1,2):
            for phrase in (PHRASES[0],PHRASES[3],PHRASES[4],PHRASES[10]):
                base, boosted = array("h"),array("h")
                async def collect(event):
                    if event.type!="audio-chunk": return
                    chunk=array("h",event.payload)
                    peak=max(map(abs,chunk))
                    # Simulate another +35% through same ceiling, applied to
                    # identical waveform. Native candidate will be checked later.
                    gain=min(1.35,27851/peak) if peak else 1.35
                    base.extend(chunk); boosted.extend(round(x*gain) for x in chunk)
                t=time.perf_counter()
                await engine.speak(phrase.encode(),collect,speaker)
                assert base and max(map(abs,boosted))<=27852
                rms=lambda a: math.sqrt(sum(x*x for x in a)/len(a))
                row["turns"].append(dict(speaker=speaker,text=phrase,seconds=time.perf_counter()-t,
                    rms_before=rms(base),rms_after=rms(boosted),peak_before=max(map(abs,base)),peak_after=max(map(abs,boosted))))
        row["warm"]=snap(engine.bridge.process.pid)
    except Exception as exc:
        row["error"]=repr(exc)
    finally:
        await engine.bridge.close(); emit(row)


if __name__=="__main__":
    op=sys.argv[1]
    if op=="setup": setup()
    elif op=="alisa-server": alisa_server(sys.argv[2],int(sys.argv[3]))
    elif op=="llm": asyncio.run(llm(sys.argv[2],int(sys.argv[3])))
    elif op=="alisa": asyncio.run(alisa(sys.argv[2],int(sys.argv[3])))
    elif op=="stt": asyncio.run(stt(sys.argv[2]))
    elif op=="edge": asyncio.run(edge("rc6-plus-35-percent-simulation"))
    else: raise ValueError(op)
