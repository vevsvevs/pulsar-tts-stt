# Alisa: GigaEdge linguistic frontend (experiment only)

Base: published beta source `0de26e16392cca1f536f2643239167be5d1a3453`.
No model/SDK/voice pin changes, no release, no package publication, no scheduled
jobs or change to main, beta, candidate branches. One separate branch CI run with
read-only contents access and artifacts for both supported architectures.

## Design

`PULSAR_EXPERIMENT_FRONTEND=legacy` (default) retains the current pipeline;
`gigaedge` uses the official pinned `TextNormalizer`, `Stresser`, EnglishReader
and morphology tables in a text-only mode of the existing native executable.
Only the text subset of the pinned TTS model package is needed. It has no VITS
acoustic ONNX sessions, no voice.json, no BERT acoustic embeddings or pause
prediction. Silero Stress and the legacy Russian/English normalizers are not
activated in this mode. The same Piper Alisa weights, eSpeak data, sample rate,
and buffering/sentence-boundary path are retained. The SDK's +before-vowel is
translated to combining acute after vowel for Piper; user-supplied combining
accents are converted back when entering the SDK. No silent fallback.

This first prototype keeps its own text process as a child of Alisa. It is
not yet a truly shared instance with GigaEdge TTS. This preserves current
worker/idle isolation and measures the frontend's actual standalone memory
overhead before deciding whether to reuse one session across both voices.
The old dependencies remain installed for A/B comparisons.

## Startup measurement

Socket readiness and actual model readiness are different. STT loads its neural
session in the existing recording/preload path; Piper opens its voice on the
first synthesis. The new private per-worker readiness marker contains PID
and the monotonic completion time of the lazy model load. The gateway only
measures the first valid marker of a worker instance and does not delay receiving
audio. Native GigaEdge TTS already initializes the model before accepting
connections; its measurement is unchanged. No LLM performance testing or
LLM lifecycle change.

The displayed metric is elapsed wall time from spawning the worker until the
primary model is initialized (for STT this naturally includes any time until
the recording actually triggers loading); it is not first audio/first
transcript latency. The latter is measured separately where applicable.
No stage-by-stage profiling at this point.

## Repeated operations identified by source review

- `gigaedge_models.prepare("tts")` invokes `check()` / `confirmed()` on each
  GigaEdge worker start: SHA-256 over all pinned TTS files, even when unchanged
  (about 267 MiB for the current package). The new text-only mode verifies its
  subset (about 75 MiB of text files plus configuration/licenses), but does not
  repeat the acoustic file checks; if a full cache is present it reuses its
  verified text files.
- Alisa's `boot.install()` verifies/extracts archives and copies runtime
  resources at container boot, not at every Alisa worker restart: the existing
  `/tmp/pulsar-alisa-ready` marker suppresses the repeated operation.
- STT's `gigaam.prepare()` is called while configuring the gateway, not on
  every recognizer worker restart; the workers load existing model sessions.
- All independent acoustic and text ONNX sessions still need initialization after
  their owning process exits; retaining them would change the RAM/idle tradeoff.

Do not remove pinned SHA verification in this experiment: this avoids conflating
the change of linguistic frontend with an integrity-cache optimization.
A later safe optimization can record validated file identity/metadata for
the lifetime of a container and re-verify on any change; test corruption,
replacements and concurrent access before adopting it.

## Evaluation

Both supported native runners, same image, single TTS inference thread, CPU
limit 2, RAM limit 2 GiB, same voice weights/dictionaries and original 22.05 kHz,
offline timed runs after verified asset prefetch. Two cold worker instances per
variant (ABBA order) with 20 identical test phrases in each. Files include
actual pre-Piper text (synthetic corpus only), startup, first audio, warm TTFA,
elapsed, RTF, sampled peak PSS, settled PSS/RSS after existing idle trimming,
and clipping diagnostics. The cold samples are process-cold with OS file cache
not deliberately flushed. PSS is the entire Alisa process tree including the
native frontend, not just Python. Peak PSS is sampled and is a lower bound.
Do not compare absolute times across different runner hardware.

Audio is produced from actual Alisa inference, not another TTS. The blind
A/B listening directory has randomized labels per phrase, separate answer key
and a listening form. Text normalization/error review and subjective listening
are necessary for stress, pronunciation and phrasing; a successful CI or WAV
generation alone cannot establish subjective quality. No new production
setting or release should be introduced until these data are reviewed.
