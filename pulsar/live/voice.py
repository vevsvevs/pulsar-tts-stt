"""One native Codex WebRTC call per wake, with full duplex station audio."""

import asyncio
import json
import re
from fractions import Fraction
from time import monotonic

import av
from aiortc import (
    AudioStreamTrack,
    RTCConfiguration,
    RTCPeerConnection,
    RTCSessionDescription,
)


class Microphone(AudioStreamTrack):
    def __init__(self):
        super().__init__()
        self.buffer = bytearray()
        self.pts = 0
        self.next = 0

    def feed(self, pcm):
        if not pcm or len(pcm) % 2 or len(self.buffer) + len(pcm) > 32000 * 12:
            raise ValueError
        self.buffer.extend(pcm)

    async def recv(self):
        await asyncio.sleep(max(0, self.next - monotonic()))
        self.next = max(self.next + 0.020, monotonic() + 0.018)
        # Recover startup latency during quiet intervals without speeding up speech.
        # Keep 100 ms of preroll, and never skip a non-quiet 20 ms frame.
        while len(self.buffer) > 3840:
            samples = memoryview(self.buffer)[:640].cast("h")
            quiet = max(samples) < 96 and min(samples) > -96
            samples.release()
            if not quiet:
                break
            del self.buffer[:640]
        frame = av.AudioFrame(format="s16", layout="mono", samples=320)
        frame.sample_rate = 16000
        frame.time_base = Fraction(1, 16000)
        frame.pts = self.pts
        self.pts += 320
        frame.planes[0].update(bytes(self.buffer[:640]).ljust(640, b"\0"))
        del self.buffer[:640]
        return frame


def command(text):
    text = text.strip().lower().strip(".,!? ")
    if len(text) > 200 or re.search(
        r"[;!?\n]|\b(если|или|потом|затем|когда|не|и|открой|закрой|запусти|включи.*выключи)\b",
        text,
    ):
        return None
    match = re.fullmatch(
        r"(?:пожалуйста,? )?(включи|выключи|отключи|погаси|зажги) "
        r"((?:свет|лампу|лампы|освещение|люстру|светильник|подсветку)(?: [а-яё0-9 -]+)?)",
        text,
    )
    if match:
        verb = "включи" if match[1] in ("включи", "зажги") else "выключи"
        return f"{verb} {match[2]}"


class Call:
    def __init__(self, client, link, session, home):
        self.client, self.link, self.session, self.home = client, link, session, home
        self.mic = Microphone()
        self.queue = asyncio.Queue(256)
        self.active = self.sent = False
        self.tail = self.next = self.unmute = 0
        self.ids = set()
        self.retired = set()
        self.last = monotonic()
        self.handled = False
        self.generation = 0
        self.track = self.action = None

    async def play(self, pcm):
        await self.link.play(self.session, pcm)

    async def finish(self, interrupt=False):
        if interrupt:
            self.retired.update(self.ids)
            self.unmute = monotonic() + 0.12
            if self.active and self.channel.readyState == "open":
                self.channel.send('{"type":"response.cancel"}')
            await self.play(b"")
        elif self.sent:
            await self.play(b"\1")
        self.active = self.sent = False
        self.ids.clear()
        self.tail = 0
        self.last = monotonic()

    async def speaker(self, track):
        convert = av.AudioResampler(format="s16", layout="stereo", rate=48000)
        while True:
            frame = await track.recv()
            for chunk in convert.resample(frame):
                data = bytes(chunk.planes[0])[: chunk.samples * 4]
                for start in range(0, len(data), 3840):
                    if not self.active or monotonic() < self.unmute:
                        continue
                    epoch = self.generation
                    await asyncio.sleep(max(0, self.next - monotonic()))
                    if epoch != self.generation or not self.active:
                        continue
                    pcm = data[start : start + 3840]
                    self.next = max(self.next + len(pcm) / 192000, monotonic() + 0.018)
                    self.sent = True
                    await self.play(pcm)

    async def event(self, data):
        kind = data.get("type")
        part = data.get("turn") or data.get("response") or data.get("item") or {}
        role = part.get("role", data.get("role"))
        ident = part.get("id") or data.get("turn_id") or data.get("response_id")
        user = role in ("user", "input")
        if kind == "input_audio_buffer.speech_started" or (
            user and kind == "turn.created"
        ):
            self.generation += 1
            self.handled = False
            if self.action:
                self.action.cancel()
            await self.finish(True)
        elif user and kind == "turn.done":
            self.transcript(part.get("transcript") or data.get("transcript"))
        elif ident and ident in self.retired:
            return
        elif kind in ("output_audio_buffer.started", "response.created") or (
            kind == "turn.created" and role in ("assistant", "output")
        ):
            if self.tail:
                await self.finish()
            if ident:
                self.ids.add(ident)
            self.active = True
            self.last = monotonic()
        elif kind == "response.cancelled" or part.get("status") in (
            "cancelled",
            "canceled",
        ):
            if self.active and (not ident or ident in self.ids):
                self.active = False
                await self.finish(True)
        elif (
            kind in ("output_audio_buffer.stopped", "response.done", "turn.done")
            and self.active
        ):
            self.tail = monotonic() + 0.24

    def transcript(self, text):
        self.last = monotonic()
        if not text or self.handled:
            return
        if text.lower().strip(" .,!?") in (
            "заверши разговор",
            "закончи разговор",
            "конец диалога",
        ):
            self.queue.put_nowait(("end", {}))
        elif self.home and (request := command(text)):
            self.handled = True
            self.action = asyncio.create_task(self.invoke(request, self.generation))

    async def invoke(self, request, epoch):
        try:
            result = await self.home(request)
        except Exception:
            result = "Home Assistant не подтвердил выполнение."
        if epoch == self.generation:
            self.queue.put_nowait(("result", (epoch, result)))

    async def run(self):
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        pc.addTrack(self.mic)
        self.channel = pc.createDataChannel("oai-events")
        thread = None

        @pc.on("track")
        def receive(track):
            if track.kind == "audio":
                self.track = asyncio.create_task(self.speaker(track))

        @pc.on("connectionstatechange")
        def state():
            if pc.connectionState == "failed":
                self.queue.put_nowait(("error", {}))

        @self.channel.on("message")
        def data(raw):
            try:
                self.queue.put_nowait(("control", json.loads(raw)))
            except (ValueError, asyncio.QueueFull):
                self.channel.close()

        try:
            await pc.setLocalDescription(await pc.createOffer())
            thread = await self.client.thread()
            self.client.events[thread] = self.queue
            prompt = (
                "Общайся естественно и кратко на русском языке. Не запускай инструменты. "
                "Не утверждай, что изменил состояние дома. "
            )
            if self.home:
                prompt += (
                    "Прямые команды включения и выключения света обрабатывает "
                    "Home Assistant. Дождись его голосового результата, не дублируй ответ."
                )
            else:
                prompt += "Управление домом отключено."
            await self.client.call(
                "thread/realtime/start",
                {
                    "threadId": thread,
                    "version": "v3",
                    "outputModality": "audio",
                    "clientManagedHandoffs": True,
                    "includeStartupContext": False,
                    "prompt": prompt,
                    "transport": {"type": "webrtc", "sdp": pc.localDescription.sdp},
                },
            )
            deadline = monotonic() + 15
            connected = False
            while True:
                if self.track and self.track.done():
                    raise ConnectionError
                now = monotonic()
                if self.tail and now >= self.tail:
                    await self.finish()
                if self.channel.readyState == "open":
                    connected = True
                elif connected or now > deadline:
                    raise ConnectionError
                if now - self.last > (60 if self.active else 30):
                    break
                try:
                    kind, args = await asyncio.wait_for(
                        self.queue.get(), 0.05 if self.tail else 0.5
                    )
                except TimeoutError:
                    continue
                if kind == "sdp":
                    await pc.setRemoteDescription(
                        RTCSessionDescription(args["sdp"], "answer")
                    )
                elif kind == "control":
                    await self.event(args)
                elif kind == "transcript/done" and args.get("role") in (
                    "user",
                    "input",
                ):
                    self.transcript(args.get("text"))
                elif (
                    kind == "itemAdded"
                    and args["item"].get("type") == "handoff_request"
                ):
                    self.transcript(args["item"].get("input_transcript"))
                elif (
                    kind == "itemAdded"
                    and args["item"].get("type") == "response.cancelled"
                ):
                    await self.event(args["item"])
                elif kind == "result" and args[0] == self.generation:
                    await self.client.call(
                        "thread/realtime/appendSpeech",
                        {"threadId": thread, "text": args[1]},
                    )
                elif kind == "end":
                    break
                elif kind in ("error", "closed"):
                    raise ConnectionError
            self.active = False
            await self.play(b"\2")
        finally:
            if thread:
                self.client.events.pop(thread, None)
            for task in (self.track, self.action):
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await pc.close()
            if thread:
                for method in ("thread/realtime/stop", "thread/unsubscribe"):
                    try:
                        await self.client.call(method, {"threadId": thread}, timeout=2)
                    except (OSError, RuntimeError, TimeoutError):
                        continue
