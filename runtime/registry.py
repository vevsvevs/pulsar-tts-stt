"""Anonymous read-only access to the Pulsar model package."""
import json
import re
import threading
import time
import urllib.error
import urllib.request

PACKAGE = "vevsvevs/pulsar-tts-stt-models"
PREFIX = f"https://ghcr.io/v2/{PACKAGE}/blobs/sha256:"
TOKEN_URL = f"https://ghcr.io/token?service=ghcr.io&scope=repository:{PACKAGE}:pull"
_lock = threading.Lock()
_token = None
_until = 0


def blob_url(digest):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid model digest")
    return PREFIX + digest


def token(timeout, expired=None):
    global _token, _until
    with _lock:
        if _token and _token != expired and time.monotonic() < _until:
            return _token
        with urllib.request.urlopen(TOKEN_URL, timeout=timeout) as response:
            if not response.url.startswith("https://ghcr.io/"):
                raise OSError("Unexpected registry token endpoint")
            data = json.loads(response.read(65536))
        value = data.get("token") or data.get("access_token")
        if not isinstance(value, str) or not value:
            raise OSError("Anonymous access to model package denied")
        _until = time.monotonic() + min(180, max(0, int(data.get("expires_in", 60)) - 10))
        _token = value
        return value


def open_blob(url, *, timeout, probe=False):
    if url != blob_url(url.removeprefix(PREFIX)):
        raise ValueError("Unexpected registry endpoint")
    bearer = token(timeout)
    for attempt in range(2):
        req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
        if probe:
            req.add_header("Range", "bytes=0-0")
        # A redirect to a signed storage URL must not carry the bearer token.
        req.add_unredirected_header("Authorization", "Bearer " + bearer)
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as error:
            if attempt or error.code not in (401, 403):
                raise
            error.close()
            bearer = token(timeout, expired=bearer)
