"""Private stdio client. Only the official binary handles OAuth credentials."""

import asyncio
import json
import os
import time
from pathlib import Path
from diagnostics import Trace, reason


class Codex:
    def __init__(self, changed, home=Path("/data/realtime")):
        self.trace = Trace()
        self.usage = None
        self.home = home
        self.changed = changed
        self.pending = {}
        self.events = {}
        self.tool_calls = {}
        self.serial = 0
        self.process = None
        self.login = None

    @property
    def alive(self):
        return (
            self.process and self.process.returncode is None and not self.reader.done()
        )

    async def start(self):
        if self.alive:
            return
        await self.stop()
        self.home.mkdir(mode=0o700, exist_ok=True)
        self.home.chmod(0o700)
        work = self.home / "empty"
        work.mkdir(mode=0o700, exist_ok=True)
        self.process = await asyncio.create_subprocess_exec(
            "codex",
            "app-server",
            "--enable",
            "realtime_conversation",
            "--disable",
            "shell_tool",
            "--forced-login-method",
            "chatgpt",
            "-c",
            'cli_auth_credentials_store="file"',
            "-c",
            'history.persistence="none"',
            "-c",
            'web_search="disabled"',
            "-c",
            'shell_environment_policy.inherit="none"',
            "-c",
            "features.remote_plugin=false",
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(self.home),
                "CODEX_HOME": str(self.home),
                "RUST_LOG": "off",
            },
            cwd=work,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=2**21,
        )
        self.reader = asyncio.create_task(self.read())
        try:
            await self.call(
                "initialize",
                {
                    "clientInfo": {"name": "pulsar_companion", "version": "1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            self.write({"method": "initialized", "params": {}})
        except BaseException:
            await self.stop()
            raise

    async def stop(self):
        if self.process:
            if self.process.returncode is None:
                self.process.terminate()
                try:
                    await asyncio.wait_for(self.process.wait(), 3)
                except TimeoutError:
                    self.process.kill()
                    await self.process.wait()
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
            self.process = self.login = None

    def write(self, data):
        self.process.stdin.write(json.dumps(data).encode() + b"\n")

    async def call(self, method, params=None, timeout=15):
        if not self.alive:
            raise ConnectionError
        self.serial += 1
        seq = self.serial
        future = self.pending[seq] = asyncio.get_running_loop().create_future()
        try:
            self.write({"id": seq, "method": method, "params": params or {}})
            async with asyncio.timeout(timeout):
                await self.process.stdin.drain()
                return await future
        except (TimeoutError, ConnectionError) as exc:
            self.trace(f"Codex {method} {type(exc).__name__}")
            raise
        finally:
            self.pending.pop(seq, None)

    def tool(self, seq, method, params):
        queue = self.tool_calls.get(params.get("threadId"))
        if (method == "item/tool/call" and queue is not None and not queue.done()
                and params.get("tool") == "end_conversation"
                and params.get("namespace") is None
                and params.get("arguments") == {}):
            self.write({"id": seq, "result": {"success": True, "contentItems": [
                {"type": "inputText", "text": "Ending this conversation."}
            ]}})
            queue.set_result(True)
        else:
            self.write({"id": seq, "error": {"code": -32601, "message": "Denied"}})

    async def read(self):
        try:
            while line := await self.process.stdout.readline():
                data = json.loads(line)
                seq, method = data.get("id"), data.get("method")
                if method and seq is not None:
                    self.tool(seq, method, data.get("params") or {})
                elif method:
                    p = data.get("params") or {}
                    if method == "account/login/completed":
                        self.login = None
                        self.changed.set()
                    if method == "turn/completed":
                        pending = self.tool_calls.get(p.get("threadId"))
                        if pending is not None and not pending.done():
                            pending.set_result(False)
                    if method.startswith("thread/realtime/"):
                        if method in (
                            "thread/realtime/error",
                            "thread/realtime/closed",
                        ):
                            self.trace(f"Codex {method} reason={reason(p)}")
                        q = self.events.get(p.get("threadId"))
                        if q is not None:
                            q.put_nowait((method.split("/", 2)[2], p))
                elif (waiter := self.pending.get(seq)) and not waiter.done():
                    if "error" in data:
                        self.trace(f"Codex RPC rejected reason={reason(data)}")
                        waiter.set_exception(RuntimeError("Codex RPC rejected"))
                    else:
                        waiter.set_result(data.get("result"))
        except Exception as exc:
            self.trace(f"Codex reader error={type(exc).__name__}")
            raise
        finally:
            self.trace("Codex reader stopped")
            for waiter in self.pending.values():
                if not waiter.done():
                    waiter.set_exception(ConnectionError())
            self.changed.set()

    async def authorize(self):
        result = await self.call("account/login/start", {"type": "chatgptDeviceCode"})
        if result["type"] != "chatgptDeviceCode":
            raise ValueError
        self.login = result

    async def logout(self):
        if self.login:
            await self.call("account/login/cancel", {"loginId": self.login["loginId"]})
        await self.call("account/logout")
        await self.stop()

    async def available(self):
        data = await self.call("account/rateLimits/read")
        limit = data["rateLimits"]
        credits = limit.get("credits") or {}
        windows = []
        for key in ("primary", "secondary"):
            window = limit.get(key) or {}
            used = window.get("usedPercent")
            if isinstance(used, (int, float)):
                windows.append(
                    {
                        "key": key,
                        "remaining": max(0, min(100, 100 - used)),
                        "minutes": window.get("windowDurationMins"),
                        "reset": window.get("resetsAt"),
                    }
                )
        self.usage = {
            "windows": windows,
            "updated": int(time.time()),
            "balance": credits.get("balance"),
            "unlimited": credits.get("unlimited"),
            "hasCredits": credits.get("hasCredits"),
        }
        if credits.get("hasCredits") or credits.get("unlimited"):
            return True
        return all(
            (limit.get(key) or {}).get("usedPercent", 0) < 100
            for key in ("primary", "secondary")
        )

    async def thread(self):
        r = await self.call(
            "thread/start",
            {
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "ephemeral": True,
                "cwd": str(self.home / "empty"),
                "environments": [],
                "runtimeWorkspaceRoots": [],
                "baseInstructions": "Voice only. Never run commands or access local data.",
            },
        )
        return r["thread"]["id"]

    async def tool_thread(self):
        r = await self.call(
            "thread/start",
            {
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "ephemeral": True,
                "cwd": str(self.home / "empty"),
                "environments": [],
                "isolatedDynamicTools": True,
                "developerInstructions": (
                    "Call end_conversation only for a clear request to end this voice "
                    "conversation or a final goodbye. Never for standalone Стоп or Хватит, "
                    "quotes, examples, negations, interruptions or device commands."
                ),
                "dynamicTools": [{
                    "type": "function",
                    "name": "end_conversation",
                    "description": "End only the current voice conversation.",
                    "inputSchema": {"type": "object", "properties": {},
                                    "additionalProperties": False},
                }],
                "baseInstructions": "Voice only. Never run commands or access local data.",
            },
        )
        if r.get("isolatedDynamicTools") is not True:
            await self.call("thread/unsubscribe", {"threadId": r["thread"]["id"]})
            raise RuntimeError("Tool isolation unavailable")
        return r["thread"]["id"]

    async def request_end(self, text):
        """Only explicit Realtime delegations can start a restricted tool turn."""
        thread = await self.tool_thread()
        decision = asyncio.get_running_loop().create_future()
        self.tool_calls[thread] = decision
        try:
            async with asyncio.timeout(15):
                await self.call("turn/start", {
                    "threadId": thread,
                    "input": [{"type": "text", "text": text}],
                })
                return await decision
        finally:
            self.tool_calls.pop(thread, None)
            try:
                await self.call("thread/unsubscribe", {"threadId": thread}, timeout=2)
            except (OSError, RuntimeError, TimeoutError):
                pass
