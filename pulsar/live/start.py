"""Wyoming remains PID 1. boot.discover consumes the Supervisor token before serving."""

import os
import subprocess
import sys

subprocess.Popen([sys.executable, "/opt/live/server.py"])
os.execv(sys.executable, [sys.executable, "/app/boot.py"])
