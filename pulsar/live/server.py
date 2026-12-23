import asyncio
import base64
import ipaddress
import json
import os
import re
import secrets
from contextlib import suppress
from pathlib import Path
from time import monotonic

from aiohttp import ClientSession, ClientTimeout, web
from provider import Codex
from wire import Link, fields

BASE = Path(__file__).parent
SETTINGS = Path("/data/live.json")
SUFFIX = "_realtime_bridge"


def stations(services):
    return {
        name[: -len(SUFFIX)]: name
        for domain in services
        if domain["domain"] == "esphome"
        for name in domain["services"]
        if re.fullmatch("[a-z0-9_]+" + SUFFIX, name)
    }


def endpoint(network, info):
    port = info["network"]["16053/tcp"]
    if not port:
        raise ValueError
    for interface in sorted(network["interfaces"], key=lambda i: not i["primary"]):
        for addr in (interface.get("ipv4") or {}).get("address", []):
            ip = ipaddress.IPv4Interface(addr).ip
            if (
                interface["enabled"]
                and interface.get("connected", True)
                and not (ip.is_loopback or ip.is_link_local)
            ):
                return f"{ip}:{port}"
    raise ValueError


class Bridge:
    def __init__(self):
        cfg = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
        self.enabled = cfg.get("enabled", False)
        self.control = cfg.get("control", False)
        self.changed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.client = Codex(self.changed)
        self.trace = self.client.trace
        self.trace.enabled = cfg.get("debug", False)
        self.greeting = cfg.get("greeting", True)
        self.gain = cfg.get("gain", 3)
        self.duck = cfg.get("duck", True)
        self.silence = cfg.get("silence", 30)
        self.recheck = False
        self.logged = False
        self.valid = False
        self.first = True
        self.retry = self.checked = 0
        self.error = ""
        self.keys, self.links = {}, {}
        self.pending = set()
        self.server = None
        self.address = None

    def ready(self):
        return bool(
            self.enabled
            and self.logged
            and self.valid
            and self.client.alive
            and monotonic() - self.checked < 100
            and monotonic() >= self.retry
        )

    async def api(self, path, body=None):
        async with self.http.request(
            "GET" if body is None else "POST",
            "http://supervisor/" + path,
            json=body,
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            return await response.json()

    async def assist(self, text):
        if not self.control or not self.ready():
            raise ValueError
        data = await self.api(
            "core/api/conversation/process",
            {"agent_id": "homeassistant", "text": text, "language": "ru"},
        )
        result = data["response"]
        speech = result["speech"]["plain"]["speech"]
        return speech[:300] or (
            "Готово"
            if result["response_type"] == "action_done"
            else "Нет подтверждения"
        )

    async def configure(self, name, address="", key=b""):
        await self.api(
            "core/api/services/esphome/" + name + SUFFIX,
            {"endpoint": address, "key": base64.b64encode(key).decode()},
        )

    async def discover(self):
        network = (await self.api("network/info"))["data"]
        info = (await self.api("addons/self/info"))["data"]
        address = endpoint(network, info)
        names = stations(await self.api("core/api/services"))
        for name in self.keys.keys() - names.keys():
            self.keys.pop(name)
            if link := self.links.get(name):
                link.writer.close()
        if not self.server:
            self.server = await asyncio.start_server(self.accept, "0.0.0.0", 16053)
        changed = address != self.address
        self.address = address
        for name in names:
            if not self.ready():
                return
            key = self.keys.setdefault(name, secrets.token_bytes(32))
            if changed or name not in self.links:
                try:
                    await self.configure(name, address, key)
                except Exception:
                    self.error = "Не удалось вызвать действие ESPHome"

    async def close(self):
        self.valid = False
        if self.server:
            self.server.close()
            self.server = None
        for task in tuple(self.pending):
            task.cancel()
        names = list(self.keys)
        self.keys.clear()
        if names:
            await asyncio.gather(
                *(self.configure(name) for name in names), return_exceptions=True
            )

    async def accept(self, reader, writer):
        name = call = task = None
        current = asyncio.current_task()
        self.pending.add(current)
        try:
            if len(self.pending) > len(self.keys) + 8 or not self.ready():
                return
            link = Link(reader, writer)
            async with asyncio.timeout(6):
                name = await link.connect(self.keys, self.ready)
            if name in self.links or not self.ready():
                return
            self.links[name] = link
            self.trace(f"{name} Noise subscribed")
            while self.ready():
                kind, raw = await link.receive(timeout=320)
                session, pcm = fields(raw)
                if not session:
                    raise ValueError
                if kind == 60001:
                    if task:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    from voice import Call

                    link.session = session
                    call = Call(
                        self.client,
                        link,
                        session,
                        self.assist if self.control else None,
                        trace=self.trace,
                        station=name,
                        greeting=self.greeting,
                        silence=self.silence,
                        gain=self.gain,
                        duck=self.duck,
                    )
                    call.log(f"station start gain_db={self.gain} duck={self.duck}")
                    task = asyncio.create_task(self.dialog(call))
                elif session == link.session and call:
                    if kind == 60002:
                        call.feed(pcm)
                    elif kind == 60004:
                        call.log("station stop")
                        link.session = 0
                        task.cancel()
                        call = None
        except (EOFError, asyncio.IncompleteReadError, ConnectionError) as exc:
            self.trace(f"{name or 'station'} transport={type(exc).__name__}")
        except Exception as exc:
            print("Pulsar link:", type(exc).__name__)
        finally:
            self.pending.discard(current)
            if name and self.links.get(name) is link:
                self.trace(f"{name} disconnected")
                del self.links[name]
            writer.close()
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def dialog(self, call):
        try:
            await call.run()
        except Exception as exc:
            call.log(f"failure={type(exc).__name__} rechecking Codex")
            print("Codex realtime:", type(exc).__name__)
            # A failed call does not imply a failed account or a broken Noise link.
            self.recheck = True
            self.changed.set()
            if call.link.session == call.session:
                try:
                    await call.play(b"")
                    await call.play(b"\2")
                except (OSError, TimeoutError):
                    call.link.writer.close()
                finally:
                    if call.link.session == call.session:
                        call.link.session = 0

    async def refresh(self):
        check_saved = self.first and (self.client.home / "auth.json").exists()
        self.first = False
        if not self.enabled and not check_saved and not self.client.alive:
            await self.close()
            await self.client.stop()
            return
        if monotonic() < self.retry:
            await self.close()
            return
        self.error = ""
        await self.client.start()
        result = await self.client.call("account/read", {"refreshToken": False})
        self.logged = (result.get("account") or {}).get("type") == "chatgpt"
        if self.logged:
            self.client.login = None
        else:
            self.client.usage = None
        if not self.logged or not self.enabled:
            await self.close()
            if not self.enabled and not self.client.login:
                await self.client.stop()
            return
        if self.recheck or not self.valid or monotonic() - self.checked > 55:
            self.recheck = False
            self.valid = await self.client.available()
            self.checked = monotonic()
        if not self.valid:
            self.error = "Лимит Codex исчерпан"
            await self.close()
            return
        try:
            await self.discover()
        except Exception:
            self.error = "Проверьте доступ к Home Assistant и порт 16053"
            await self.close()

    async def monitor(self):
        while True:
            self.changed.clear()
            async with self.lock:
                try:
                    await self.refresh()
                except Exception as exc:
                    print("Codex check:", type(exc).__name__)
                    self.error = "Codex недоступен. Повторная проверка автоматически"
                    await self.close()
                    self.retry = monotonic() + 30
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self.changed.wait(),
                    20 if self.enabled or self.client.login else None,
                )

    async def action(self, request):
        if request.headers.get("X-Pulsar") != "1":
            raise web.HTTPForbidden()
        action = request.match_info["name"]
        async with self.lock:
            silence = None
            if action == "silence":
                value = request.query.get("seconds", "")
                if not re.fullmatch(r"[0-9]{1,3}", value) or not 5 <= int(value) <= 120:
                    raise web.HTTPBadRequest()
                silence = int(value)
            if action == "audio":
                gain = request.query.get("gain")
                duck = request.query.get("duck")
                if gain not in ("0", "3", "6", "9") or duck not in ("0", "1"):
                    raise web.HTTPBadRequest()
            preference = action in ("silence", "audio") or action in (
                "debug-on",
                "debug-off",
                "greet-on",
                "greet-off",
            )
            if not preference:
                self.retry = 0
            try:
                if action == "login":
                    await self.client.start()
                    await self.client.authorize()
                elif action == "logout":
                    self.enabled = False
                    await self.close()
                    await self.client.start()
                    await self.client.logout()
                    self.client.usage = None
                    self.trace.lines.clear()
                    self.logged = self.enabled = False
                elif action in ("on", "off"):
                    self.enabled = action == "on"
                    if not self.enabled:
                        await self.close()
                elif action == "audio":
                    self.gain = int(gain)
                    self.duck = duck == "1"
                elif silence is not None:
                    self.silence = silence
                elif action in ("debug-on", "debug-off"):
                    self.trace.enabled = action == "debug-on"
                    if not self.trace.enabled:
                        self.trace.lines.clear()
                    self.trace(f"diagnostics enabled stations={len(self.links)}")
                elif action in ("greet-on", "greet-off"):
                    self.greeting = action == "greet-on"
                elif action in ("allow", "deny"):
                    self.control = action == "allow"
                else:
                    raise web.HTTPBadRequest()
                temp = SETTINGS.with_suffix(".tmp")
                temp.write_text(
                    json.dumps(
                        {
                            "enabled": self.enabled,
                            "control": self.control,
                            "debug": self.trace.enabled,
                            "greeting": self.greeting,
                            "gain": self.gain,
                            "duck": self.duck,
                            "silence": self.silence,
                        }
                    )
                )
                temp.replace(SETTINGS)
            except (RuntimeError, ConnectionError, OSError, TimeoutError):
                raise web.HTTPBadGateway()
            finally:
                if not preference:
                    self.changed.set()
        return web.json_response({})

    async def logs(self, request):
        return web.Response(
            text="\n".join(self.trace.lines) + "\n",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": 'attachment; filename="pulsar-realtime.log"',
            },
        )

    async def status(self, request):
        login = self.client.login or {}
        return web.json_response(
            {
                "enabled": self.enabled,
                "control": self.control,
                "debug": self.trace.enabled,
                "greeting": self.greeting,
                "gain": self.gain,
                "duck": self.duck,
                "silence": self.silence,
                "usage": self.client.usage if self.logged else None,
                "logged": self.logged,
                "ready": self.ready(),
                "error": self.error,
                "code": login.get("userCode"),
                "url": login.get("verificationUrl"),
                "devices": {
                    n: ("Разговор" if self.links[n].session else "Подключена")
                    if n in self.links
                    else "Ожидание"
                    for n in self.keys
                },
            },
            headers={"Cache-Control": "no-store"},
        )

    async def lifespan(self, app):
        token = os.environ.pop("SUPERVISOR_TOKEN", "")
        async with ClientSession(
            headers={"Authorization": "Bearer " + token}, timeout=ClientTimeout(total=7)
        ) as self.http:
            monitor = asyncio.create_task(self.monitor())
            try:
                yield
            finally:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
                await self.close()
                await self.client.stop()


@web.middleware
async def ingress(request, handler):
    if request.remote != "172.30.32.2":
        raise web.HTTPForbidden()
    return await handler(request)


async def index(request):
    return web.FileResponse(BASE / "index.html")


if __name__ == "__main__":
    os.umask(0o077)
    bridge = Bridge()
    app = web.Application(middlewares=[ingress])
    app.cleanup_ctx.append(bridge.lifespan)
    app.router.add_get("/", index)
    app.router.add_get("/status", bridge.status)
    app.router.add_get("/logs", bridge.logs)
    app.router.add_post("/{name}", bridge.action)
    web.run_app(app, host="0.0.0.0", port=8099, access_log=None)
