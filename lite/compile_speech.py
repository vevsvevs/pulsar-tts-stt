"""Cache bytecode for the imports shared by speech workers in the immutable image."""
import py_compile
import sys
from pathlib import Path

# Import only the control, audio and inference modules. No settings or user data,
# no sockets, model loading or execution of the add-on entrypoint.
import component_worker
import settings
import shared_speech
import recognition
import output_mode
import resampler
import wyoming.server
import wyoming.tts
import importlib.metadata
import onnx_asr
import onnxruntime

paths = {Path(module.__file__).resolve() for module in list(sys.modules.values())
         if str(getattr(module, "__file__", "")).endswith(".py")}
total = count = 0
for path in sorted(paths):
    if not (path.is_relative_to("/app") or path.is_relative_to("/usr/local/lib/python3.12")):
        continue
    compiled = Path(py_compile.compile(str(path), doraise=True,
                    invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH))
    total += compiled.stat().st_size
    count += 1
if not {Path('/app/component_worker.py'), Path('/app/recognition.py'),
        Path('/app/shared_speech.py'), Path('/app/resampler.py')} <= paths:
    raise RuntimeError("Unexpected speech module locations")
print("SPEECH_BYTECODE", count, total)
