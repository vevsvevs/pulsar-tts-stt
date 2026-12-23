"""Station originates TCP. Companion remains the ESPHome Noise initiator."""

import asyncio
import re
import struct

from noise.connection import NoiseConnection

SUITE = b"Noise_NNpsk0_25519_ChaChaPoly_SHA256"


def uint(n):
    if not 0 <= n <= 0xFFFFFFFF:
        raise ValueError
    out = bytearray()
    while n >= 128:
        out.append(128 | (n & 127))
        n >>= 7
    out.append(n)
    return bytes(out)


def fields(data):
    pos = 0

    def read():
        nonlocal pos
        value = 0
        for shift in range(0, 35, 7):
            if pos == len(data):
                raise ValueError
            b = data[pos]
            pos += 1
            value |= (b & 127) << shift
            if b < 128 and value <= 0xFFFFFFFF:
                return value
        raise ValueError

    session, payload = 0, None
    while pos < len(data):
        tag = read()
        if tag == 8:
            session = read()
        elif tag == 18:
            size = read()
            if size > len(data) - pos:
                raise ValueError
            payload = data[pos : pos + size]
            pos += size
        else:
            raise ValueError
    return session, payload


def message(session, pcm):
    if not session or len(pcm) > 3840 or (len(pcm) % 4 and pcm not in (b"\1", b"\2")):
        raise ValueError
    return b"\x08" + uint(session) + b"\x12" + uint(len(pcm)) + pcm


class Link:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.noise = NoiseConnection.from_name(SUITE)
        self.session = 0

    async def frame(self):
        marker, size = struct.unpack(">BH", await self.reader.readexactly(3))
        if marker != 1 or not 1 <= size <= 16384:
            raise ValueError
        return await self.reader.readexactly(size)

    def write(self, data):
        self.writer.write(struct.pack(">BH", 1, len(data)) + data)

    async def send(self, kind, body=b""):
        self.write(self.noise.encrypt(struct.pack(">HH", kind, len(body)) + body))
        async with asyncio.timeout(1):
            await self.writer.drain()

    async def receive(self, timeout=None):
        while True:
            # A ping is link activity even if no voice session is running.
            async with asyncio.timeout(timeout):
                raw = self.noise.decrypt(await self.frame())
            kind, size = struct.unpack(">HH", raw[:4])
            if len(raw) != size + 4:
                raise ValueError
            if kind == 7:
                await self.send(8)
            elif kind == 5:
                await self.send(6)
                raise EOFError
            elif kind != 8:
                return kind, raw[4:]

    async def connect(self, keys, ready):
        self.write(b"")
        hello = await self.frame()
        if hello[0] != 1:
            raise ValueError
        name = re.sub("[^a-z0-9_]+", "_", hello[1:].split(b"\0")[0].decode().lower())
        key = keys[name]
        self.noise.set_as_initiator()
        self.noise.set_psks(key)
        self.noise.set_prologue(b"NoiseAPIInit\0\0")
        self.noise.start_handshake()
        self.write(b"\0" + self.noise.write_message())
        reply = await self.frame()
        if reply[0] != 0 or self.noise.read_message(reply[1:]):
            raise ValueError
        await self.send(1, b"\x0a\x06Pulsar\x10\x01\x18\x0a")
        if (await self.receive())[0] != 2 or not ready() or keys.get(name) != key:
            raise ValueError
        await self.send(60000)
        kind, data = await self.receive()
        if kind != 60000 or fields(data)[0] != 1:
            raise ValueError
        return name

    async def play(self, session, pcm):
        if self.session == session:
            await self.send(60003, message(session, pcm))
