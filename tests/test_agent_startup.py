"""Exercise the private startup protocol and the public error boundary without weights."""
import asyncio
import json
import os
import signal
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

import gigaedge_conversation as agent
from agent_startup import AgentBridge, BadHandshake, Startup, reason
from ha_assist import AssistCore, CatalogError, LocalAdapter
from worker import StartupReported

READY = 0x47454331
PHASES = b"CONFLAYOLOADLINKMCPIWARM"
PRIVATE = "do-not-log-test-token-or-house"


def child(script):
    return AgentBridge(sys.executable, ("-c", script), READY)


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def test_real_pipe_and_first_turn_framing(self):
        bridge = child(f"import os; os.write(1, {PHASES!r}+b'1CEG'+(42).to_bytes(4, 'little'))")
        try:
            await bridge.open()
            self.assertEqual(await bridge.read_u32(), 42)
        finally:
            await bridge.close()

    async def test_eof_and_signal_keep_cause_after_close(self):
        for command, code in (("raise SystemExit(1)", 1), ("os.kill(os.getpid(), 9)", -9)):
            with self.subTest(code=code):
                bridge = child("import os; os.write(1, b'CONFLAYOLOAD'); " + command)
                with self.assertRaises(asyncio.IncompleteReadError):
                    await bridge.open()
                self.assertIsNone(bridge.process)
                self.assertEqual(bridge.exit_code, code)
                self.assertIn("загрузка модели", bridge.phase)

    async def test_cancel_deadline_and_bad_handshake_are_not_oom(self):
        bridge = child("import time; time.sleep(20)")
        bridge.timeout = .05
        with self.assertRaises(TimeoutError):
            await bridge.open()
        self.assertIsNone(bridge.exit_code)
        self.assertIsNone(bridge.process)
        bad = child("import os; os.write(1, b'LOAD')")
        with self.assertRaises(BadHandshake):
            await bad.open()
        self.assertIsNone(bad.process)
        bridge = child("import time; time.sleep(20)")
        task = asyncio.create_task(bridge.open())
        while not bridge.process and not task.done():
            await asyncio.sleep(.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(bridge.process)

    async def test_real_backend_never_forwards_untrusted_diagnostics(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder/"model").mkdir()
            (folder/"meta.json").write_text("{}")
            (folder/"model/config.yaml").write_text("{}")
            (folder/"model/function_calling.gguf").touch()
            fake = folder/"bridge"
            fake.write_text(f"#!{sys.executable}\nimport os,sys\n"
                            f"print({PRIVATE!r},file=sys.stderr)\n"
                            "assert 'SUPERVISOR_TOKEN' not in os.environ\n"
                            "assert 'PULSAR_HA_TOKEN' not in os.environ\n"
                            "os.write(1,b'CONFLAYOLOAD')\nsys.exit(71)\n")
            fake.chmod(0o755)
            backend = agent.Backend(folder, 1, api=Mock())
            with patch.object(agent, "BINARY", str(fake)), patch.dict(os.environ, {"SUPERVISOR_TOKEN":PRIVATE,
                    "PULSAR_HA_TOKEN":PRIVATE}), self.assertLogs(agent.LOG, "ERROR") as log:
                with self.assertRaises(StartupReported):
                    await backend.open()
            self.assertEqual(len(log.output), 1)
            line = log.output[0]
            self.assertIn("ALLOC", line)
            self.assertIn("загрузка модели", line)
            self.assertIn("exit=71", line)
            self.assertNotIn(PRIVATE, line)
            self.assertIsNone(backend.bridge)
            self.assertIsNone(backend.local)
            self.assertIsNone(backend.temp)

    async def test_private_ha_config_error(self):
        backend = agent.Backend("unused", 1)
        with patch.dict(os.environ, {"PULSAR_HA_URL": PRIVATE, "PULSAR_HA_TOKEN": PRIVATE}), \
                self.assertLogs(agent.LOG, "ERROR") as log, self.assertRaises(StartupReported):
            await backend.open()
        self.assertIn("HA_CONFIG", log.output[0])
        self.assertNotIn(PRIVATE, log.output[0])
        self.assertIsNone(backend.bridge)

    async def test_missing_model_is_reported_without_file_path(self):
        with tempfile.TemporaryDirectory() as work:
            backend = agent.Backend(Path(work)/PRIVATE, 1, api=Mock())
            with self.assertLogs(agent.LOG, "ERROR") as log, self.assertRaises(StartupReported):
                await backend.open()
            self.assertIn("MISSING_FILE", log.output[0])
            self.assertNotIn(PRIVATE, log.output[0])
            self.assertIsNone(backend.temp)


class SafeErrors(unittest.TestCase):
    def test_signals_and_oom_counter(self):
        exc = asyncio.IncompleteReadError(b"",4)
        self.assertIn("EARLY_EXIT", reason(exc, 1, None, None))
        self.assertIn("SIGILL", reason(exc, -signal.SIGILL, 0, 0))
        self.assertIn("SIGSEGV", reason(exc, -signal.SIGSEGV, 0, 0))
        for before, after in ((None,None), (4,4), (5,4)):
            self.assertNotIn("OOM", reason(exc, -signal.SIGKILL, before, after))
        self.assertIn("OOM", reason(exc, -signal.SIGKILL, 4, 5))
        self.assertIn("SSE4.2", reason(exc, 72, None, None))
        self.assertIn("MCP_TIMEOUT", reason(exc, 73, 4, 5))
        self.assertNotIn(PRIVATE, reason(ValueError(PRIVATE), None, None, None))

    def test_supervisor_catalog_error_reaches_only_local_log(self):
        websocket = Mock()
        ws = websocket.create_connection.return_value
        ws.recv.side_effect = [
            json.dumps({"type":"auth_required"}), json.dumps({"type":"auth_ok"}),
            json.dumps({"id":1, "type":"result", "success":False,
                        "error":{"code":"unauthorized", "message":PRIVATE}})]
        local = LocalAdapter(AssistCore(PRIVATE))
        try:
            req = urllib.request.Request(local.url,
                    json.dumps({"jsonrpc":"2.0","id":1,"method":"tools/list"}).encode(),
                    {"Authorization":"Bearer "+local.secret})
            with patch.dict(sys.modules, {"websocket":websocket}):
                with urllib.request.urlopen(req,timeout=3) as r:
                    result = json.load(r)
            self.assertEqual(result["error"], {"code":-32000, "message":"Assist unavailable"})
            self.assertEqual(local.catalog_failure, ("HA_DENIED", "homeassistant/expose_entity/list"))
            line = Startup().report(RuntimeError(PRIVATE), Mock(phase="MCP",exit_code=73), local)
            for value in ("HA_DENIED", "homeassistant/expose_entity/list", "MCP_TIMEOUT"):
                self.assertIn(value, line)
            for value in (PRIVATE, local.secret, local.url):
                self.assertNotIn(value, line)
        finally:
            local.close()

    def test_ha_errors_are_bounded(self):
        websocket = Mock()
        ws = websocket.create_connection.return_value
        api = AssistCore(PRIVATE)
        with patch.dict(sys.modules, {"websocket":websocket}):
            for failure, code in ((TimeoutError(PRIVATE),"HA_TIMEOUT"),
                                  (ConnectionRefusedError(PRIVATE),"HA_CONNECT")):
                websocket.create_connection.side_effect = failure
                with self.assertRaises(CatalogError) as cm:
                    api.snapshot()
                self.assertEqual(cm.exception.code,code)
                self.assertNotIn(PRIVATE,str(cm.exception))
            websocket.create_connection.side_effect = None
            ws.recv.side_effect = ['{"type":"auth_required"}', '{"type":"auth_invalid"}']
            with self.assertRaises(CatalogError) as cm:
                api.snapshot()
            self.assertEqual(cm.exception.code, "HA_AUTH")
            local = Mock(catalog_failure=(PRIVATE, PRIVATE))
            self.assertNotIn(PRIVATE,Startup().report(RuntimeError(PRIVATE), None, local))


if __name__ == "__main__":
    unittest.main()
