"""Select checks from the prepared pins, independently of the requested scan scope."""
import json
import re


NOTES = {"CHANGELOG.md", "pulsar/next.md", "pulsar/repository.md", "THIRD_PARTY_NOTICES"}
RULES = {"runtime/latin_ru.py", "runtime/units_ru.py", "runtime/stress_fix_ru.py",
         "voices/alisa/user.txt"}
LOCKS = {"requirements/common.lock", "requirements/runtime-amd64.lock",
         "requirements/runtime-arm64.lock", "lite/convert.lock"}
MANIFESTS = {"lite/update_sources.json", "lite/sources.json", "lite/upstream.json",
             "runtime/gigaedge_models.json", "runtime/gigaam_catalog.json",
             "runtime/ruaccent_models.json", "voices/alisa/manifest.json"}
VERSION = re.compile(rb'^version: "[0-9]+\.[0-9]+\.[0-9]+"$', re.M)
NATIVE_AGENT = {"native/gigaedge/" + name for name in
                ("conversation.cpp", "scene.inc", "scene_cache.py")}
NATIVE_TTS = {"native/gigaedge/" + name for name in
              ("speech_dynamics.h", "tts.cpp", "prepared_acoustic.h", "text_frontend.h")}

# Only dependencies with known consumers go here. In particular numpy,
# onnxruntime, wyoming and build tools require the full suite.
PACKAGES = {
    "onnx-asr": "stt",
    # AssistCore also backs the STT/TTS-only socket for early voice lookup.
    "websocket-client": "agent recognition boot",
    # Piper also selects a different eSpeak dictionary for the Silero profile.
    **dict.fromkeys(("docopt", "eng-to-ipa", "num2words", "piper-tts", "razdel", "ruaccent",
                     "sentence-stream", "silero-stress", "wyoming-piper"), "frontend"),
    # Silero export only. These packages are removed from the runtime image.
    **dict.fromkeys(("torch", "onnx", "ml-dtypes", "filelock", "fsspec", "jinja2",
                     "markupsafe", "mpmath", "networkx", "sympy"), "frontend"),
}
PIN = re.compile(r"([a-zA-Z0-9_.-]+)(?:==[a-zA-Z0-9_.+!-]+|"
                 r" @ https://download(?:-r2)?\.pytorch\.org/whl/cpu/torch-\S+\.whl)"
                 r"(?:[ \t]+--hash=sha256:[0-9a-f]{64})+")


def _lock(data):
    pins = {}
    directives = []
    for line in re.sub(r"\\\n[ \t]*", " ", data.decode()).splitlines():
        if not line or line.startswith("#"):
            continue
        if line.startswith("-"):
            directives.append(line)
            continue
        match = PIN.fullmatch(line)
        if not match:
            raise ValueError("unrecognized dependency pin")
        name = re.sub("[-_.]+", "-", match[1]).lower()
        if name in pins or (" @ " in line and name != "torch"):
            raise ValueError("unexpected dependency")
        pins[name] = line  # Hash-only updates count too.
    return directives, pins


def _changed(old, new):
    if not isinstance(old, dict) or not isinstance(new, dict) or old.keys() != new.keys():
        raise ValueError("unexpected inventory change")
    return {key for key in old if old[key] != new[key]}


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate key")
    return obj


def _files(old, new):
    names = _changed(old["files"], new["files"])
    for name in names:
        if set(new["files"][name]) != {"sha256", "size"}:
            raise ValueError("unknown metadata")
    return names


def _edge(repo, old, new):
    if _changed(old, new) - {"revision", "files"}:
        return {"all"}
    files = _files(old, new)
    if repo == "ai-sage/GigaEdge-LLM":
        return {"agent", "cpu"}
    if repo != "ai-sage/GigaEdge-Models":
        return {"all"}
    # The scanner advances the repository revision even for a single voice.
    # Only the actual resources tell us whether shared text also changed.
    groups = set()
    for name in files:
        if name.startswith("tts/model/text/"):
            groups.add("frontend")
        elif name.startswith("tts/"):
            groups.add("edge")
        else:
            return {"all"}
    return groups or {"frontend"}


def _manifest(path, old, new):
    keys = _changed(old, new)
    if not keys:
        # GigaAM uses the order of catalog entries for model enumeration.
        return {"stt"} if path == "runtime/gigaam_catalog.json" else set()
    if path == "lite/update_sources.json":
        if keys - {"sdk", "silero_torch"}:
            return {"all"}
        if "sdk" in keys:
            if _changed(old["sdk"], new["sdk"]) != {"revision"}:
                return {"all"}
            return {"frontend", "agent", "cpu", "lifecycle"}
        return {"frontend"}
    if path == "lite/sources.json":
        groups = set()
        for key in keys:
            if key == "previous":
                previous = _changed(old[key], new[key])
                if previous - {"version", "voice", "normalizer"}:
                    return {"all"}
                if "normalizer" in previous and _changed(
                        old[key]["normalizer"], new[key]["normalizer"]) - {"rev", "sha"}:
                    return {"all"}
                groups.add("alisa")
            elif key in {"normalizer", "num2words", "piper", "espeak"}:
                if _changed(old[key], new[key]) - {"rev", "sha", "url"}:
                    return {"all"}
                groups.add("frontend")
            else:
                return {"all"}
        return groups
    if path == "lite/upstream.json":
        if keys - {"files", "revision"} or _changed(old["files"], new["files"]) - RULES:
            return {"all"}
        return {"frontend"}
    if path == "runtime/gigaedge_models.json":
        return set().union(*(_edge(key, old[key], new[key]) for key in keys))
    if path == "runtime/gigaam_catalog.json":
        # A new generation extends the test matrix automatically.
        if keys - {"models"} or old["models"].keys() - new["models"].keys():
            return {"all"}
        for generation, entry in new["models"].items():
            if not generation.isdecimal() or set(entry) != {"repository", "revision", "parts", "files"}:
                return {"all"}
            if set(entry["parts"]) != {f"v{generation}_{variant}" for variant in
                                       ("ctc", "e2e_ctc", "rnnt", "e2e_rnnt")}:
                return {"all"}
            if generation in old["models"]:
                _files(old["models"][generation], entry)
        return {"stt"}
    if path == "runtime/ruaccent_models.json" and keys <= {"revision", "files"}:
        _files(old, new)
        return {"frontend"}
    if path == "voices/alisa/manifest.json" and keys <= {"version", "epoch", "files"}:
        _files(old, new)
        return {"alisa"}
    return {"all"}


def classify(path: str, old: bytes | None, new: bytes | None) -> set[str] | None:
    """Return extra test groups, or None for paths owned by the source selector."""
    if path in NOTES:
        return set()
    if path in NATIVE_AGENT:
        return {"agent", "cpu"}
    if path in NATIVE_TTS:
        return {"edge", "frontend", "lifecycle"}
    if path == "lite/debian-packages.json" or path.startswith(("native/", "runtime/native/")):
        return {"all"}
    if path.startswith("requirements/") and path not in LOCKS:
        return {"all"}
    if path in RULES:
        return {"frontend"}
    if path == "voices/alisa/SHA256SUMS":
        return {"alisa"}
    if path == "runtime/gigaam.py":
        return {"stt"}
    if path not in MANIFESTS and path not in LOCKS and path != "config.yaml":
        return None
    if not old or not new:
        return {"all"}
    if old == new:
        return set()
    try:
        if path == "config.yaml":
            before, after = VERSION.subn(b"", old), VERSION.subn(b"", new)
            return set() if before == after and before[1] == 1 else {"all"}
        if path in LOCKS:
            previous, a = _lock(old)
            current, b = _lock(new)
            if previous != current:
                return {"all"}
            groups = {group for name in _changed(a, b) for group in PACKAGES[name].split()}
        else:
            groups = _manifest(path, json.loads(old, object_pairs_hook=_unique),
                               json.loads(new, object_pairs_hook=_unique))
        return {"all"} if "all" in groups else groups
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return {"all"}
