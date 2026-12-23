import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiortc import (
    AudioStreamTrack,
    RTCConfiguration,
    RTCPeerConnection,
    RTCSessionDescription,
)
from noise.connection import NoiseConnection
from provider import Codex
from server import Bridge, endpoint, stations
from voice import Call, command
from wire import SUITE, Link, fields, message


class Realtime(unittest.IsolatedAsyncioTestCase):
    def test_wire(self):
        for sid in (1, 128, 0xFFFFFFFF):
            for pcm in (b"", b"\1", b"\2", bytes(3840)):
                self.assertEqual(fields(message(sid, pcm)), (sid, pcm))
        self.assertEqual(message(1, b""), b"\x08\x01\x12\x00")
        for invalid in (b"\x08\x80", b"\x12\x03x", b"\x00"):
            self.assertRaises(ValueError, fields, invalid)
        self.assertRaises(ValueError, message, 2, bytes(3844))
        self.assertRaises(ValueError, message, 0, b"")

    def test_ha(self):
        devices = stations(
            [
                {
                    "domain": "esphome",
                    "services": {"pulsar_1_realtime_bridge": {}, "other": {}},
                }
            ]
        )
        self.assertEqual(devices, {"pulsar_1": "pulsar_1_realtime_bridge"})
        self.assertEqual(
            endpoint(
                {
                    "interfaces": [
                        {
                            "primary": True,
                            "enabled": True,
                            "ipv4": {"address": ["192.168.1.5/24"]},
                        }
                    ]
                },
                {"network": {"16053/tcp": 16054}},
            ),
            "192.168.1.5:16054",
        )
        self.assertFalse(Bridge().ready())
        self.assertEqual(command("Погаси свет на кухне!"), "выключи свет на кухне")
        for text in [
            "Не выключи свет",
            "Открой дверь",
            "Если выключи свет",
            "Включи свет; открой дверь",
        ]:
            self.assertIsNone(command(text))

    async def test_login_when_off(self):
        bridge = Bridge()
        bridge.client = Mock(alive=True, login=None)
        bridge.client.start = AsyncMock()
        bridge.client.stop = AsyncMock()
        bridge.client.call = AsyncMock(return_value={"account": {"type": "chatgpt"}})
        bridge.first = False
        await bridge.refresh()
        self.assertTrue(bridge.logged)
        self.assertFalse(bridge.ready())
        bridge.client.stop.assert_awaited_once()
        bridge.enabled = True
        bridge.client.available = AsyncMock(return_value=False)
        bridge.discover = AsyncMock()
        await bridge.refresh()
        self.assertFalse(bridge.ready())
        bridge.discover.assert_not_awaited()
        bridge.client.available.return_value = True
        await bridge.refresh()
        self.assertTrue(bridge.ready())
        bridge.discover.assert_awaited_once()
        bridge.client.alive = False
        self.assertFalse(bridge.ready())

    async def test_assist_once(self):
        assist = AsyncMock(return_value="Готово")
        call = Call(None, None, 1, assist)
        call.transcript("Выключи свет на кухне")
        call.transcript("Выключи свет на кухне")
        await call.action
        assist.assert_awaited_once_with("выключи свет на кухне")
        self.assertEqual(call.queue.get_nowait(), ("result", (0, "Готово")))

    async def test_startup_buffer(self):
        from voice import Microphone

        mic = Microphone()
        mic.feed(bytes(6400) + b"\x01\x10" * 3200)
        frame = await mic.recv()
        self.assertEqual(bytes(frame.planes[0]), b"\x01\x10" * 320)
        self.assertEqual(len(mic.buffer), 5760)

    async def test_real_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = Codex(asyncio.Event(), Path(tmp))
            try:
                await client.start()
                self.assertIsNone((await client.call("account/read"))["account"])
                thread = await client.thread()
                self.assertTrue(thread)
                await client.call("thread/unsubscribe", {"threadId": thread})
            finally:
                await client.stop()

    async def handshake(self, ready):
        key = os.urandom(32)
        result = asyncio.get_running_loop().create_future()

        async def handler(r, w):
            link = Link(r, w)
            try:
                name = await link.connect({"pulsar_one": key}, lambda: ready)
                result.set_result(name)
            except ValueError:
                result.set_result(None)
            finally:
                w.close()

        async with await asyncio.start_server(handler, "127.0.0.1", 0) as listener:
            r, w = await asyncio.open_connection(*listener.sockets[0].getsockname())
            station = Link(r, w)
            station.noise = NoiseConnection.from_name(SUITE)
            station.noise.set_as_responder()
            station.noise.set_psks(key)
            station.noise.set_prologue(b"NoiseAPIInit\0\0")
            station.noise.start_handshake()
            try:
                self.assertEqual(await r.readexactly(3), b"\1\0\0")
                station.write(b"\1pulsar-one\0aabbccddeeff\0")
                station.noise.read_message((await station.frame())[1:])
                station.write(b"\0" + station.noise.write_message())
                self.assertEqual((await station.receive())[0], 1)
                await station.send(2)
                if ready:
                    self.assertEqual(await station.receive(), (60000, b""))
                    await station.send(7)
                    self.assertEqual(
                        station.noise.decrypt(await station.frame()), b"\0\x08\0\0"
                    )
                    await station.send(60000, b"\x08\x01")
                else:
                    self.assertEqual(await r.read(), b"")
                self.assertEqual(await result, "pulsar_one" if ready else None)
            finally:
                w.close()
                await w.wait_closed()

    async def test_noise(self):
        async with asyncio.timeout(5):
            await self.handshake(True)
            await self.handshake(False)

    async def test_barge(self):
        link = Mock(play=AsyncMock())
        call = Call(None, link, 9, None)
        call.channel = Mock(readyState="open")
        await call.event({"type": "response.created", "response": {"id": "a"}})
        await call.event({"type": "input_audio_buffer.speech_started"})
        link.play.assert_awaited_with(9, b"")
        call.channel.send.assert_called_once()
        await call.event({"type": "output_audio_buffer.started", "response_id": "a"})
        self.assertFalse(call.active)
        await call.event(
            {"type": "turn.created", "turn": {"id": "b", "role": "assistant"}}
        )
        self.assertTrue(call.active)

    async def test_greeting(self):
        client = Mock(call=AsyncMock())
        call = Call(client, None, 1, None, greeting=True)
        call.channel = Mock(readyState="open")
        call.opened = True
        call.maybe_greet("t")
        self.assertIsNone(call.greet_task)
        call.started = True
        call.maybe_greet("t")
        call.maybe_greet("t")
        await call.greet_task
        client.call.assert_awaited_once_with(
            "thread/realtime/appendSpeech",
            {"threadId": "t", "text": "Слушаю."},
            timeout=4,
        )
        call = Call(client, Mock(play=AsyncMock()), 2, None, greeting=True)
        call.opened = call.started = True
        call.channel = Mock(readyState="open")
        call.maybe_greet("t")
        await call.event({"type": "input_audio_buffer.speech_started"})
        await call.greet_task
        self.assertEqual(client.call.await_count, 1)

    async def test_diagnostics(self):
        from diagnostics import Trace, reason
        from unittest.mock import patch

        trace = Trace()
        call = Call(
            None, Mock(play=AsyncMock()), 3, None, trace=trace, station="pulsar"
        )
        call.channel = Mock(readyState="open")
        with patch("builtins.print") as output:
            await call.event({"type": "response.created"})
            output.assert_not_called()
            trace.enabled = True
            await call.event({"type": "input_audio_buffer.speech_started"})
            await call.event(
                {
                    "type": "error",
                    "error": {
                        "code": "response_cancel_not_active",
                        "message": "secret text",
                    },
                }
            )
            await call.event(
                {
                    "type": "turn.done",
                    "turn": {"role": "user", "transcript": "secret text"},
                }
            )
            lines = str(output.call_args_list)
            self.assertIn("send response.cancel", lines)
            self.assertIn("response_cancel_not_active", lines)
            self.assertNotIn("secret text", lines)
            self.assertEqual(reason({"reason": "secret text"}), "unknown")

    async def test_webrtc(self):
        from unittest.mock import patch

        self.enterContext(
            patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"])
        )
        peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        peer.addTrack(AudioStreamTrack())
        received = asyncio.Event()
        client = Mock(thread=AsyncMock(return_value="t"), events={})
        link = Mock(play=AsyncMock())
        call = Call(client, link, 42, None)
        call.mic.feed(bytes(640))

        @peer.on("datachannel")
        def opened(ch):
            ch.send('{"type":"turn.created","turn":{"role":"assistant","id":"a"}}')

        async def rpc(method, params, **kwargs):
            if method == "thread/realtime/start":
                self.assertEqual(params["version"], "v3")
                await peer.setRemoteDescription(
                    RTCSessionDescription(params["transport"]["sdp"], "offer")
                )
                await peer.setLocalDescription(await peer.createAnswer())
                client.events["t"].put_nowait(
                    ("sdp", {"sdp": peer.localDescription.sdp})
                )

        async def play(sid, pcm):
            if len(pcm) == 3840 and sid == 42:
                received.set()

        client.call = rpc
        link.play.side_effect = play
        task = asyncio.create_task(call.run())
        try:
            async with asyncio.timeout(12):
                await received.wait()
                frame = await peer.getReceivers()[0].track.recv()
                self.assertEqual(frame.sample_rate, 48000)
                call.transcript("Заверши разговор")
                await task
                link.play.assert_awaited_with(42, b"\2")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await peer.close()


if __name__ == "__main__":
    unittest.main()
