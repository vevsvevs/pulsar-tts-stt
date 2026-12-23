"""Wyoming remains PID 1. Keep Supervisor credentials out of its environment."""

import os
import subprocess
import sys

subprocess.Popen([sys.executable, "/opt/live/server.py"])
os.environ.pop("SUPERVISOR_TOKEN", None)
os.execv(sys.executable, [sys.executable, "/app/boot.py"])
