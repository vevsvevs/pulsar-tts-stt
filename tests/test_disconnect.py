"""Public TCP connection failures must not be reported as model failures."""
import asyncio
import json
import socket
import struct
import unittest
from unittest.mock import AsyncMock, Mock

from gateway import Gateway, information, write_client
from worker import Worker, ClientDisconnected
from wyoming.event import Event, async_write_event, async_read_event


class Output:
    def __init__(self, fail=False):
        self.events = []
        self.closed = False
        self.fail = fail
        self.body = bytearray()

    def writelines(self, lines):
        if self.closed:
            raise TypeError("'NoneType' object is not callable")
        self.events.append(json.loads(b''.join(lines))['type'])

    def write(self, data):
        self.body.extend(data)

    def is_closing(self):
        return self.closed

    async def drain(self):
        if self.fail:
            self.closed = True
            raise ConnectionResetError("Connection lost")

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


def source(*kinds):
    r = asyncio.StreamReader()
    for kind in kinds:
        r.feed_data((json.dumps({'type': kind}) + '\n').encode())
    r.feed_eof()
    return r


class DisconnectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.worker = Worker('stt', 'test', '.', 0)
        self.worker._connect = AsyncMock(return_value=(source('transcript'), Output()))
        self.gateway = Gateway({'stt': self.worker}, information(False, None))

    async def turn(self, out):
        await self.gateway.handle(source('transcribe', 'audio-stop'), out)
        self.assertEqual(self.worker.active, 0)
        self.assertEqual(self.gateway.active['stt'], 0)
        self.assertFalse(self.gateway.clients)

    async def test_disconnect_on_transcript_then_next_client(self):
        failed = Output(fail=True)
        with self.assertNoLogs('pulsar.gateway', 'ERROR'):
            await self.turn(failed)
            self.worker._connect.return_value = (source('transcript'), Output())
            good = Output()
            await self.turn(good)
        self.assertEqual(failed.events, ['transcript'])
        self.assertEqual(good.events, ['transcript'])
        self.assertEqual(self.worker.failures, 0)
        self.assertEqual(self.worker.requests, 2)

    async def test_worker_eof_reaches_live_client_once(self):
        self.worker._connect.return_value = (source(), Output())
        out = Output()
        with self.assertLogs('pulsar.gateway', 'ERROR'):
            await self.turn(out)
        self.assertEqual(out.events, ['error'])
        self.assertEqual(json.loads(out.body)['code'], 'stt_failed')
        self.assertEqual(self.worker.failures, 1)

    async def test_closed_before_or_during_write(self):
        w = Output()
        w.closed = True
        with self.assertRaises(ClientDisconnected):
            await write_client(Event(type='transcript'), w)
        self.assertFalse(w.events)
        w.closed = False
        def close_first(_):
            w.closed = True
            raise TypeError("closed transport")
        w.writelines = close_first
        with self.assertRaises(ClientDisconnected):
            await write_client(Event(type='transcript'), w)
        w.closed = False
        w.writelines = Mock(side_effect=TypeError("serialization"))
        with self.assertRaises(TypeError):
            await write_client(Event(type='transcript'), w)

    async def test_client_disappears_during_upload(self):
        self.worker._connect.return_value = (asyncio.StreamReader(), Output())
        out = Output()
        await asyncio.wait_for(self.gateway.handle(source('transcribe'), out), 2)
        self.assertEqual(out.events, [])
        self.assertEqual(self.worker.failures, 0)
        self.assertEqual(self.worker.active, 0)

    async def test_tcp_reset_after_audio_stop_and_recovery(self):
        # Wait until the public input has ended. The internal transcript
        # only becomes available after a TCP reset, as in slow recognition.
        ready, done = asyncio.Event(), asyncio.Event()
        replies = asyncio.StreamReader()
        class Request(Output):
            async def drain(self):
                if self.events[-1] == 'audio-stop':
                    ready.set()
        self.worker._connect.return_value = (replies, Request())
        errors = []
        async def handler(r, w):
            try:
                await self.gateway.handle(r, w)
            except Exception as exc:
                errors.append(type(exc).__name__)
            finally:
                done.set()
        server = await asyncio.start_server(handler, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        async def client():
            r, w = await asyncio.open_connection('127.0.0.1', port)
            for k in ('transcribe', 'audio-stop'):
                await async_write_event(Event(type=k), w)
            return r, w
        async with server, asyncio.timeout(8):
            with self.assertNoLogs('pulsar.gateway', 'ERROR'):
                _, w = await client()
                await ready.wait()
                w.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                                      struct.pack('ii', 1, 0))
                w.transport.abort()
                await asyncio.sleep(.05)
                replies.feed_data(b'{"type":"transcript"}\n')
                await done.wait()
                done.clear()
                self.worker._connect.return_value = (source('transcript'), Output())
                r, w = await client()
                self.assertEqual((await async_read_event(r)).type, 'transcript')
                w.close()
                await w.wait_closed()
                await done.wait()
        self.assertEqual(self.worker.failures, 0)
        self.assertEqual(self.worker.requests, 2)
        self.assertEqual(self.worker.active, 0)
        self.assertEqual(errors, [])


if __name__ == '__main__':
    unittest.main()
