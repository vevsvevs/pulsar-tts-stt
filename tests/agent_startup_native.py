"""Run in the image with no network, after the verified conversation model is cached."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PRIVATE = "never-log-the-credential"
MODEL = Path("/data/gigaedge/function_calling")


def failure(folder, *expected):
    # Exercise the actual Python worker, not a stand-in for the SDK.
    result = subprocess.run(
        [sys.executable, "-m", "component_worker", "conversation", "/tmp/unused.sock", str(folder), "1"],
        env={**os.environ, "SUPERVISOR_TOKEN": PRIVATE},
        capture_output=True, text=True, timeout=60)
    log = result.stderr + result.stdout
    assert PRIVATE not in log and "Traceback" not in log and "IncompleteReadError" not in log
    lines = [line for line in log.splitlines() if "Pulsar Conversation" in line]
    assert len(lines) == 1, (result.returncode, len(lines))
    assert result.returncode == 78 and all(s in lines[0] for s in expected), lines[0]
    print("DIAGNOSTIC_OK", lines[0], flush=True)


with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    failure(root, "MISSING_FILE", "подготовка файлов")
    (root/"model").mkdir()
    (root/"meta.json").write_text("{}")
    (root/"model/config.yaml").write_text("nodes: []")
    (root/"model/function_calling.gguf").touch()
    failure(root, "настройка модели", "exit=1")

# In an isolated container with no Supervisor the real model loads and the
# MCP client asks the local adapter for tools. That step must remain identifiable.
assert (MODEL/"model/function_calling.gguf").is_file()
failure(MODEL, "HA_CONNECT", "websocket", "HA=Supervisor", "MCP_TIMEOUT")
