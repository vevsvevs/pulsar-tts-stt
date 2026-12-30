#!/bin/bash
# Exercise the exact image that will be promoted, with all speech services off.
set -euo pipefail
image=${1:?expected a local image}
options=$(mktemp)
cid=
cleanup() {
  local status=$?
  if [[ -n $cid ]]; then
    if (( status )); then docker logs "$cid" || true; fi
    docker rm -f "$cid" >/dev/null || true
  fi
  rm -f "$options"
}
trap cleanup EXIT
printf '{"tts":false,"stt":false,"conversation":false}\n' > "$options"
cid=$(docker run -d --pull=never --network none -v "$options:/data/options.json:ro" "$image")
docker exec -i "$cid" python - "$(sha256sum runtime/settings.html)" "$(sha256sum runtime/monitor.html)" "${2:-}" <<'PY'
import hashlib
import json
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


def get(path, token=None):
    headers = {"Authorization": "Bearer " + token} if token else {}
    with urlopen(Request("http://127.0.0.1:8099" + path, headers=headers), timeout=5) as response:
        assert response.status == 200, path
        return response.read()


deadline = time.monotonic() + 30
while True:
    try:
        home = get("/")
        break
    except URLError as exc:
        if not isinstance(exc.reason, ConnectionRefusedError) or time.monotonic() >= deadline:
            raise
        time.sleep(0.2)

monitor = get("/monitor")
if sys.argv[3] == "--settings-at-root":
    # Only for a synthetic overlay on a previously verified legacy server.
    settings = home
else:
    assert home == monitor, "The default page must be the monitor"
    settings = get("/settings")
for body, reference in ((settings, sys.argv[1]), (monitor, sys.argv[2])):
    digest, filename = reference.split()
    assert body and hashlib.sha256(body).hexdigest() == digest, f"HTTP page differs from {filename}"
rows = json.loads(get("/api/status"))["components"]
assert rows and all(row["state"] == "disabled" and row["pid"] is None for row in rows), "Unexpected workers"
token = Path("/data/web-admin.token").read_text().strip()
view = json.loads(get("/api/settings", token))
assert not view["error"], view["error"]
assert all(view["settings"][key] is False for key in ("tts", "stt", "conversation"))
print("Verified both HTML pages, status and authenticated settings offline")
PY
docker stop -t 10 "$cid" >/dev/null
test "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 0
