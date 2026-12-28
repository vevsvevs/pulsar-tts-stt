"""Allowlisted conversation startup diagnostics. Never forward SDK/HA output."""

import asyncio
import contextlib
import errno
import os
import signal
import time

import memory
from gigaedge_native import Bridge, U32

# Keep these in order with native/gigaedge/conversation.cpp. No strings from
# the SDK, subprocess environment, model, tools or HA may reach the log.
PHASES = (
    (b"CONF", "настройка модели"),
    (b"LAYO", "проверка структуры модели"),
    (b"LOAD", "загрузка модели GigaEdge"),
    (b"LINK", "создание локального подключения MCP"),
    (b"MCPI", "подключение к Assist через MCP"),
    (b"WARM", "первичный запуск модели"),
)
HA_ERRORS = {
    "HA_CONNECT": "нет соединения с Home Assistant",
    "HA_AUTH": "Home Assistant отклонил авторизацию",
    "HA_DENIED": "Home Assistant отказал в доступе",
    "HA_TIMEOUT": "истекло время ожидания Home Assistant",
    "HA_UNSUPPORTED": "команда недоступна в этой версии Home Assistant",
    "HA_REQUEST": "Home Assistant отклонил запрос каталога",
    "HA_REPLY": "не удалось обработать ответ Home Assistant",
}
HA_OPERATIONS = {"websocket", "homeassistant/expose_entity/list", "config/entity_registry/list",
                 "config/device_registry/list", "config/area_registry/list", "get_states", "catalog"}


class BadHandshake(RuntimeError):
    pass


class AgentBridge(Bridge):
    # One budget for the entire handshake. Leave time to report failure before
    # Worker enforces the outer 180-second deadline.
    timeout = 170
    phase = "запуск движка"
    exit_code = None

    async def handshake(self):
        try:
            async with asyncio.timeout(self.timeout):
                for tag, phase in PHASES:
                    if await self.process.stdout.readexactly(4) != tag:
                        raise BadHandshake()
                    self.phase = phase
                if await self.process.stdout.readexactly(4) != U32.pack(self.expected_ready):
                    raise BadHandshake()
        except asyncio.IncompleteReadError:
            # stdout EOF can precede the child watcher. Collect a natural
            # exit status before close() has a chance to send its own SIGKILL.
            with contextlib.suppress(TimeoutError):
                self.exit_code = await asyncio.wait_for(self.process.wait(), 0.5)
            raise


def reason(exc, code, before, after):
    if code is not None and code < 0:
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = f"signal={-code}"
        if code == -signal.SIGILL:
            return f"{name} · недопустимая инструкция, проверьте поддержку инструкций процессора"
        if code == -signal.SIGKILL and before is not None and after is not None and after > before:
            return f"{name} · во время запуска в контейнере зафиксирован OOM-kill"
        return f"{name} · процесс завершён сигналом"
    if code == 71 or isinstance(exc, MemoryError) or getattr(exc, "errno", None) == errno.ENOMEM:
        return "ALLOC · не удалось выделить память"
    if code == 72:
        return "CPU · для агента на x86-64 нужны SSE4.2 и POPCNT, проверьте настройки процессора виртуальной машины"
    if code == 73:
        return "MCP_TIMEOUT · локальный сервис MCP не подтвердил готовность за 15 с"
    if code == 75:
        return "GRAPH_TIMEOUT · обработка графа не завершилась за 5 с"
    if isinstance(exc, TimeoutError):
        return "TIMEOUT · истекло время ожидания готовности"
    if isinstance(exc, FileNotFoundError):
        return "MISSING_FILE · отсутствует необходимый файл"
    if isinstance(exc, PermissionError):
        return "ACCESS · недостаточно прав на чтение или запуск"
    if getattr(exc, "errno", None) == errno.ENOSPC:
        return "DISK_FULL · недостаточно места"
    if isinstance(exc, BadHandshake):
        return "PROTOCOL · неверный ответ движка при запуске"
    if isinstance(exc, asyncio.IncompleteReadError):
        return "EARLY_EXIT · движок закрыл канал до готовности"
    return "START_FAILED · ошибка инициализации"


class Startup:
    CONFIG = "параметры подключения"

    def __init__(self):
        self.started = time.monotonic()
        self.before = memory.container()["oom_kills"]
        self.phase = self.CONFIG

    def report(self, exc, bridge, local):
        phase = bridge.phase if bridge else self.phase
        code = bridge.exit_code if bridge else None
        stats = memory.container()
        fields = ["Pulsar Conversation", "запуск не удался", phase]
        failure = local.catalog_failure if local else None
        if failure:
            key, op = failure
            if key in HA_ERRORS:
                fields.append(f"{key} · {HA_ERRORS[key]}")
            if op in HA_OPERATIONS:
                fields.append(op)
        if phase == self.CONFIG and isinstance(exc, ValueError):
            fields.append("HA_CONFIG · проверьте параметры подключения к Home Assistant")
        else:
            fields.append(reason(exc, code, self.before, stats["oom_kills"]))
        if code is not None:
            fields.append(f"exit={code}")
        mode = "прямое" if os.environ.get("PULSAR_HA_URL") else "Supervisor"
        fields += [f"HA={mode}", os.uname().machine, f"{time.monotonic()-self.started:.1f} с"]
        if stats["limit_bytes"] is not None:
            fields.append(f"лимит памяти {stats['limit_bytes']//1048576} МиБ")
        return " · ".join(fields)
