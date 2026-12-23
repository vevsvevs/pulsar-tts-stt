"""Log only local labels, numeric codes and known protocol states. Never dump a payload."""

from collections import deque
from datetime import datetime, timezone

# Free-form errors may include SDP, credentials or conversation text.
REASONS = {
    "response_cancel_not_active": (
        "response_cancel_not_active",
        "no active response",
        "no active generation",
    ),
    "response_already_active": (
        "response_already_active",
        "already has an active response",
    ),
    "cancelled": ("cancelled", "canceled"),
    "rate_limit": ("rate_limit", "rate limit", "quota", "429"),
    "authentication": ("unauthorized", "authentication", "401", "invalid_token"),
    "forbidden": ("forbidden", "403"),
    "expired": ("expired", "session_expired"),
    "timeout": ("timeout", "timed out"),
    "unsupported": ("unsupported", "not supported", "unknown event"),
    "invalid_request": ("invalid_request", "invalid request"),
    "server_error": ("server_error", "internal server", "service unavailable"),
    "transport": ("transport", "connection reset", "broken pipe", "websocket"),
    "client_request": ("client_request", "requested", "user_stop"),
    "completed": ("completed", "normal closure"),
    "connection_closed": ("connection_closed", "connection closed", "disconnected"),
}


def reason(payload):
    if not isinstance(payload, dict):
        payload = {"message": payload}
    details = payload.get("error") or payload
    if not isinstance(details, dict):
        details = {"message": details}
    code = details.get("code")
    parts = [details.get(k) for k in ("code", "reason", "message", "type")]
    result = next(
        (
            name
            for part in parts
            if isinstance(part, str)
            for name, patterns in REASONS.items()
            if any(pattern in part.lower() for pattern in patterns)
        ),
        "unknown",
    )
    if type(code) is int and abs(code) <= 99999:
        result += f" rpc={code}"
    return result


class Trace:
    def __init__(self, enabled=False):
        self.enabled = enabled
        self.lines = deque(maxlen=500)

    def __call__(self, event):
        if self.enabled:
            now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            line = f"[Realtime] {now} {event}"
            self.lines.append(line)
            print(line, flush=True)
