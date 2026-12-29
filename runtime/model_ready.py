"""Report readiness of lazy neural sessions, not just the listening socket."""
import contextlib
import os
import time
from pathlib import Path


def ready_path(socket):
    return Path(str(socket) + ".model-ready")


def mark_model_ready(socket, started):
    ready = time.monotonic()
    marker = ready_path(socket)
    temp = marker.with_suffix(".tmp")
    try:
        # PID and monotonic clock prevent an old worker's marker being reused.
        temp.write_text(f"{os.getpid()} {started} {ready}", encoding="ascii")
        temp.replace(marker)
    except OSError:
        # Monitoring must not prevent speech.
        with contextlib.suppress(OSError):
            temp.unlink(missing_ok=True)
