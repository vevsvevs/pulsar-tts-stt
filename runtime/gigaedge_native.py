"""Private binary subprocess protocol with explicit readiness and failure bounds."""

import asyncio
import contextlib
import struct
import diagnostics
from pathlib import Path

U32 = struct.Struct("<I")


class Bridge:
    # Native diagnostic logs are suppressed in production. Test fixtures can opt in.
    diagnostics = False
    def __init__(self, binary, args, ready, env=None, *, pass_fds=()):
        self.pass_fds = pass_fds
        self.binary = str(binary)
        self.args = tuple(map(str, args))
        self.expected_ready = ready
        self.env = env
        self.process = None
        self.lock = asyncio.Lock()

    async def open(self):
        if self.process is not None and self.process.returncode is None:
            return
        if not Path(self.binary).is_file():
            raise FileNotFoundError("GigaEdge binary not installed")
        self.process = await asyncio.create_subprocess_exec(
            self.binary, *self.args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=None if self.diagnostics else asyncio.subprocess.DEVNULL,
            env=self.env, pass_fds=self.pass_fds,
        )
        try:
            await self.handshake()
        except BaseException:
            await self.close()
            raise

    async def handshake(self):
        if await self.read_u32(180) != self.expected_ready:
            raise RuntimeError("Bad native bridge handshake")

    async def read_exact(self, n, timeout=90):
        proc = self.process
        try:
            return await asyncio.wait_for(proc.stdout.readexactly(n), timeout)
        except asyncio.IncompleteReadError:
            # Capture a natural exit before cleanup can send its own SIGKILL.
            if proc.returncode is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), .5)
            diagnostics.process_exit(proc.returncode)
            raise

    async def read_u32(self, timeout=90):
        return U32.unpack(await self.read_exact(4, timeout))[0]

    async def send(self, data):
        self.process.stdin.write(data)
        await asyncio.wait_for(self.process.stdin.drain(), 10)

    async def close(self):
        p, self.process = self.process, None
        if p is None:
            return
        if p.stdin:
            p.stdin.close()
        if p.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(p.wait(), 4)

