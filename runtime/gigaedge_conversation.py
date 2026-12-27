"""Text-only GigaEdge function calling, with isolated and short-lived dialogue context."""

import asyncio
import logging
import os
import shutil
import struct
import tempfile
import time
from pathlib import Path

from conversation import Reply, handler_factory
from agent_startup import AgentBridge, Startup
from worker import StartupReported
from ha_assist import AssistCore, LocalAdapter
from wyoming.server import AsyncServer

BINARY = "/usr/local/bin/pulsar-gigaedge-conversation"
CORE = Path(__file__).with_name("gigaedge_core.yaml")
LOG = logging.getLogger(__name__)


class Backend:
    def __init__(self, path, threads, api=None):
        self.api = api
        self.local = None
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
        startup = Startup()
        try:
            if self.api is None:
                self.api = AssistCore()
            await self._start(startup)
        except Exception as exc:
            LOG.error("%s", startup.report(exc, self.bridge, self.local))
            await self.close()
            raise StartupReported() from None
        except BaseException:
            await self.close()
            raise

    async def _start(self, startup):
        startup.phase = "подготовка файлов модели"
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
        env.pop("PULSAR_MCP_TOKEN", None)
        env.pop("PULSAR_HA_URL", None)
        env.pop("PULSAR_HA_TOKEN", None)
        startup.phase = "запуск локального адаптера Assist"
        self.local = LocalAdapter(self.api)
        env["GIGA_EDGE_HA_TOKEN"] = self.local.secret
        self.bridge = AgentBridge(BINARY, (root, self.threads, self.local.url, "female"), 0x47454331, env)
        await self.bridge.open()

    async def close(self):
        if self.bridge is not None:
            await self.bridge.close()
            self.bridge = None
        if self.local is not None:
            self.local.close()
            self.local = None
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
        room = ""
        if device or satellite:
            try:
                room = await asyncio.to_thread(self.api.room, context)
            except Exception:
                LOG.warning("HA source area unavailable; no default room")
        key = (ident, device, satellite, room) if isinstance(ident, str) and ident else None
        reset = key is None or self.context != key or time.monotonic() - self.last > 45
        flags = int(reset) | (2 if self.follow and not reset else 0)
        data = text.encode("utf-8")
        local = self.local
        local.adapter.begin(context)
        try:
            room_data = room.encode("utf-8")
            await self.bridge.send(struct.pack("<III", len(data), flags, len(room_data)) + data + room_data)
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
        finally:
            local.adapter.end()


async def serve(socket, model, threads):
    backend = Backend(model, threads)
    await backend.open()
    try:
        await AsyncServer.from_uri("unix://" + socket).run(handler_factory(backend))
    finally:
        await backend.close()
