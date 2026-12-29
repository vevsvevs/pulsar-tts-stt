"""Run the shipped agent with only the x86 features reported by QEMU."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gigaedge_conversation as agent
from gigaedge_models import CONVERSATION
from virtual_ha import VirtualAPI
from worker import StartupReported


class AgentCPU(unittest.IsolatedAsyncioTestCase):
    async def open_agent(self, profile):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        wrapper = Path(work.name) / "bridge"
        wrapper.write_text('#!/bin/sh\nexec /probe/qemu -cpu "$PROFILE" /usr/local/bin/pulsar-gigaedge-conversation "$@"\n')
        wrapper.chmod(0o755)
        backend = agent.Backend(CONVERSATION, 2, api=VirtualAPI())
        self.addAsyncCleanup(backend.close)
        with patch.object(agent, "BINARY", str(wrapper)), patch.dict(os.environ, PROFILE=profile):
            await backend.open()
        return backend

    def test_cpu_library_selection(self):
        for profile in ('Haswell', 'Haswell,-avx2', 'Haswell,-fma', 'Haswell,-f16c',
                        'Haswell,-bmi2', 'Nehalem'):
            with self.subTest(profile=profile):
                output = subprocess.check_output([
                    '/probe/qemu', '-cpu', profile, '/lib64/ld-linux-x86-64.so.2',
                    '--list', '/usr/local/bin/pulsar-gigaedge-conversation'
                ], text=True, stderr=subprocess.PIPE)
                library = next(line for line in output.splitlines() if 'libggml-cpu' in line)
                self.assertIn('/usr/local/', library)
                self.assertEqual('glibc-hwcaps/x86-64-v3/' in library, profile == 'Haswell')
                print('CPU_LIBRARY', profile, library.strip(), flush=True)

    async def test_report_missing_instruction(self):
        for profile in ("core2duo", "Nehalem,-popcnt"):
            with self.subTest(profile=profile), self.assertLogs(agent.LOG, "ERROR") as log:
                with self.assertRaises(StartupReported):
                    await self.open_agent(profile)
                self.assertEqual(len(log.output), 1)
                self.assertIn("exit=72", log.output[0])
                self.assertIn("SSE4.2 и POPCNT", log.output[0])

    async def test_assist_without_avx_fma_or_bmi2(self):
        backend = await self.open_agent("Nehalem")
        # The model, HA catalog, MCP registration and the warm-up graph must
        # all be live. Full turns run natively to preserve the production timeout.
        self.assertIsNone(backend.bridge.process.returncode)
        self.assertIsNone(backend.local.catalog_failure)
        print("CPU_READY Nehalem", flush=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
