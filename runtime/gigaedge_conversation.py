"""Text-only GigaEdge function calling, with isolated and short-lived dialogue context."""

import os
import shutil
import struct
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from conversation import Reply, handler_factory
from gigaedge_native import Bridge
from wyoming.server import AsyncServer

BINARY = "/usr/local/bin/pulsar-gigaedge-conversation"
CORE = Path(__file__).with_name("gigaedge_core.yaml")


def settings(cfg):
    url = cfg.get("ha_mcp_url", "http://homeassistant:8123/api/mcp/assist")
    token = cfg.get("ha_mcp_token", "") or os.getenv("PULSAR_MCP_TOKEN", "")
    room = cfg.get("conversation_room", "") or ""
    if not isinstance(url, str):
        raise ValueError("Invalid MCP URL")
    u = urlsplit(url)
    if (u.scheme not in ("http", "https") or not u.hostname or u.username or
        u.password or u.fragment or any(c.isspace() for c in url)):
        raise ValueError("Invalid MCP URL")
    if not isinstance(token, str) or not token or len(token) > 8192 or any(c.isspace() for c in token):
        raise ValueError("MCP token required")
    if not isinstance(room, str) or len(room) > 128:
        raise ValueError("Invalid room")
    return url, token, room


class Backend:
    def __init__(self, path, threads, cfg):
        self.url, self.token, self.room = settings(cfg)
        self.model = Path(path)
        self.threads = threads
        self.temp = None
        self.bridge = None
        self.context = None
        self.follow = False
        self.last = 0

    async def open(self):
        if self.bridge is not None and self.bridge.process is not None and self.bridge.process.returncode is None:
            return
        await self.close()
        self.temp = tempfile.TemporaryDirectory(prefix="pulsar-conversation-")
        root = Path(self.temp.name)
        (root / "meta.json").write_text('{"core":"core","parts":{"function_calling":"function_calling"}}')
        (root / "core").mkdir()
        shutil.copyfile(CORE, root / "core/config.yaml")
        part = root / "function_calling"
        (part / "model").mkdir(parents=True)
        shutil.copyfile(self.model / "meta.json", part / "meta.json")
        shutil.copyfile(self.model / "model/config.yaml", part / "model/config.yaml")
        (part / "model/function_calling.gguf").symlink_to(self.model / "model/function_calling.gguf")
        env = dict(os.environ)
        env.pop("SUPERVISOR_TOKEN", None)
        env["GIGA_EDGE_HA_TOKEN"] = self.token
        self.bridge = Bridge(BINARY, (root, self.threads, self.url, self.room, "female"), 0x47454331, env)
        try:
            await self.bridge.open()
        except BaseException:
            await self.close()
            raise

    async def close(self):
        if self.bridge is not None:
            await self.bridge.close()
            self.bridge = None
        if self.temp is not None:
            self.temp.cleanup()
            self.temp = None
        self.context, self.follow, self.last = None, False, 0

    async def ask(self, text, context):
        await self.open()
        # Only retain the last explicit session, with the same device/satellite,
        # for at most 45 seconds. Never share unspecified or interleaved sessions.
        ident = context.get("conversation_id")
        device, satellite = context.get("device_id"), context.get("satellite_id")
        key = (ident, device, satellite) if isinstance(ident, str) and ident else None
        reset = key is None or self.context != key or time.monotonic() - self.last > 45
        flags = int(reset) | (2 if self.follow and not reset else 0)
        data = text.encode("utf-8")
        try:
            await self.bridge.send(struct.pack("<II", len(data), flags) + data)
            status = await self.bridge.read_u32(70)
            size = await self.bridge.read_u32(5)
            if status not in (0, 1, 2) or not 0 < size <= 64000:
                raise RuntimeError("Bad conversation reply")
            reply = (await self.bridge.read_exact(size, 5)).decode("utf-8")
            self.context, self.follow, self.last = key if status else None, status == 2, time.monotonic()
            return Reply(reply, status != 0, status == 2)
        except BaseException:
            # Unknown tool outcome: never automatically replay the user's command.
            await self.close()
            raise


async def serve(socket, model, threads, cfg):
    backend = Backend(model, threads, cfg)
    await backend.open()
    try:
        await AsyncServer.from_uri("unix://" + socket).run(handler_factory(backend))
    finally:
        await backend.close()
