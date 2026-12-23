"""One native Codex WebRTC call per wake, with full duplex station audio."""

import asyncio
import json
import re
import math
from array import array
from functools import lru_cache
from fractions import Fraction
from time import monotonic

import av
from diagnostics import reason
from aiortc import (
    AudioStreamTrack,
    RTCConfiguration,
    RTCPeerConnection,
    RTCSessionDescription,
)


PACKET = 1920  # 10 ms at 48 kHz stereo S16LE


@lru_cache(maxsize=5)
def gain_table(db):
    factor = 10 ** (db / 20)
    # Linear to -3 dBFS, then smoothly approach full scale without wrapping.
    def sample(i):
        x = i * factor
        if abs(x) <= 23000:
            return round(x)
        return round(math.copysign(23000 + 9767 * math.tanh((abs(x) - 23000) / 9767), x))
    return array("h", (sample(i) for i in range(-32768, 32768)))


def amplify(pcm, db):
    if not db:
        return pcm
    table = gain_table(db)
    return array("h", (table[x + 32768] for x in memoryview(pcm).cast("h"))).tobytes()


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
    def __init__(
        self,
        client,
        link,
        session,
        home,
        *,
        trace=None,
        station="",
        greeting=False,
        silence=30,
        gain=0,
        duck=True,
    ):
        self.trace = trace
        self.station = station
        self.greeting = greeting
        self.silence = silence
        self.gain = gain
        self.duck = duck
        self.loud_samples = self.duck_until = 0
        self.speaking = False
        self.greet_task = None
        self.greeting_until = 0
        self.started = self.opened = self.busy = False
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
        self.track = self.action = self.delegation = None
        self.handoffs = set()

    def log(self, event):
        if self.trace:
            self.trace(f"{self.station} session={self.session} {event}")

    def maybe_greet(self, thread):
        if (
            self.greeting
            and self.started
            and self.opened
            and not self.busy
            and self.greet_task is None
        ):
            self.greet_task = asyncio.create_task(self.greet(thread))

    async def greet(self, thread):
        # Continuous PCM includes silence. Only provider speech events mark activity.
        await asyncio.sleep(0.5)
        if (
            self.busy
            or self.active
            or self.generation
            or self.channel.readyState != "open"
        ):
            self.log("greeting skipped")
            return
        try:
            self.log("greeting requested via appendText")
            self.greeting_until = monotonic() + 4
            await self.client.call(
                "thread/realtime/appendText",
                {
                    "threadId": thread,
                    "role": "user",
                    "text": "Произнеси вслух только одно слово «Слушаю». Затем дождись моего вопроса.",
                },
                timeout=4,
            )
            self.log("greeting request acknowledged")

        except Exception as exc:
            self.greeting_until = 0
            self.log(f"greeting failed={type(exc).__name__}")

    def feed(self, pcm):
        self.mic.feed(pcm)
        if not (self.duck and self.sent and self.active):
            self.loud_samples = 0
            return
        # A local energy gate may hear echo. Never cancel a turn based on it.
        samples = memoryview(pcm).cast("h")
        if sum(x * x for x in samples) < len(samples) * 650 ** 2:
            self.loud_samples = 0
            return
        self.loud_samples += len(samples)
        if self.loud_samples >= 960:
            now = monotonic()
            if now >= self.duck_until:
                self.log("local duck")
            self.duck_until = now + 0.22

    async def play(self, pcm):
        await self.link.play(self.session, pcm)

    async def finish(self, interrupt=False):
        self.duck_until = self.loud_samples = 0
        if interrupt:
            self.retired.update(self.ids)
            self.unmute = monotonic() + 0.12
            # After turn.done only the local playout tail is active.
            if self.active and self.tail:
                self.log("turn complete, flush only")
            elif self.active and self.channel.readyState == "open":
                self.log("send response.cancel")
                self.channel.send('{"type":"response.cancel"}')
            self.active = False
            self.log(f"flush playback mic_queue_ms={len(self.mic.buffer) // 32}")
            await self.play(b"")
        elif self.sent:
            self.log("playback ended")
            await self.play(b"\1")
        self.active = self.sent = False
        self.ids.clear()
        self.tail = 0
        self.last = monotonic()

    def check_greeting_audio(self, pcm):
        # Standalone speech can arrive before a turn marker. Ignore RTP silence.
        if self.greeting_until and not self.busy and monotonic() < self.greeting_until:
            samples = memoryview(pcm).cast("h")
            if samples and (max(samples) > 160 or min(samples) < -160):
                self.greeting_until = 0
                self.log("greeting audio before turn marker")
                self.active = self.busy = True
                self.tail = monotonic() + 1.5

    async def speaker(self, track):
        convert = av.AudioResampler(format="s16", layout="stereo", rate=48000)
        while True:
            frame = await track.recv()
            for chunk in convert.resample(frame):
                data = bytes(chunk.planes[0])[: chunk.samples * 4]
                for start in range(0, len(data), PACKET):
                    if self.greeting_until and not self.active:
                        self.check_greeting_audio(data[start : start + PACKET])
                    if not self.active or monotonic() < self.unmute:
                        continue
                    epoch = self.generation
                    await asyncio.sleep(max(0, self.next - monotonic()))
                    if epoch != self.generation or not self.active:
                        continue
                    pcm = data[start : start + PACKET]
                    pcm = amplify(pcm, -18 if monotonic() < self.duck_until else self.gain)
                    duration = len(pcm) / 192000
                    self.next = max(self.next + duration, monotonic() + duration * 0.85)
                    if not self.sent:
                        self.log("playback started")
                    self.sent = True
                    await self.play(pcm)

    async def event(self, data):
        kind = data.get("type")
        part = data.get("turn") or data.get("response") or data.get("item") or {}
        role = part.get("role", data.get("role"))
        ident = part.get("id") or data.get("turn_id") or data.get("response_id")
        user = role in ("user", "input")
        if kind in (
            "input_audio_buffer.speech_started",
            "input_audio_buffer.speech_stopped",
            "turn.created",
            "turn.done",
            "response.created",
            "response.cancelled",
            "response.done",
            "output_audio_buffer.started",
            "output_audio_buffer.stopped",
        ):
            self.greeting_until = 0
            self.busy = True
            speaker = (
                "user"
                if user
                else "assistant"
                if role in ("assistant", "output")
                else "-"
            )
            self.log(
                f"{kind} role={speaker} active={self.active} generation={self.generation}"
            )
        if kind == "error":
            self.log(f"WebRTC control error reason={reason(data)}")
        if part.get("status") in ("failed", "cancelled", "canceled"):
            self.log(
                f"response {part['status']} reason={reason(part.get('status_details'))}"
            )
        if kind == "input_audio_buffer.speech_started" or (
            user and kind == "turn.created"
        ):
            self.speaking = True
            self.generation += 1
            self.handled = False
            if self.action:
                self.action.cancel()
            await self.finish(True)
        elif kind == "input_audio_buffer.speech_stopped":
            self.speaking = False
            self.last = monotonic()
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
            self.speaking = False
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

    def idle(self, now):
        return not (self.active or self.speaking) and now >= self.last + self.silence

    def transcript(self, text):
        self.speaking = False
        self.busy = True
        self.last = monotonic()
        if not text or self.handled:
            return
        if self.home and (request := command(text)):
            self.handled = True
            self.action = asyncio.create_task(self.invoke(request, self.generation))

    async def invoke(self, request, epoch):
        try:
            result = await self.home(request)
        except Exception:
            result = "Home Assistant не подтвердил выполнение."
        if epoch == self.generation:
            self.queue.put_nowait(("result", (epoch, result)))

    async def delegate(self, text, epoch):
        try:
            accepted = await self.client.request_end(text)
        except (OSError, RuntimeError, TimeoutError):
            self.log("end_conversation unavailable")
            return
        if not accepted:
            self.log("handoff completed without end_conversation")
        elif epoch != self.generation:
            self.log("stale end_conversation ignored")
        if accepted and epoch == self.generation:
            self.queue.put_nowait(("end", epoch))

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
            self.log(f"WebRTC state={pc.connectionState} ICE={pc.iceConnectionState}")
            if pc.connectionState == "failed":
                self.queue.put_nowait(("rtc_failed", {}))

        @pc.on("iceconnectionstatechange")
        def ice():
            self.log(f"ICE state={pc.iceConnectionState}")

        @self.channel.on("open")
        def opened():
            self.log("WebRTC channel open")
            self.opened = True
            self.maybe_greet(thread)

        @self.channel.on("close")
        def closed():
            self.log("WebRTC channel closed")

        @self.channel.on("message")
        def data(raw):
            try:
                self.queue.put_nowait(("control", json.loads(raw)))
            except (ValueError, asyncio.QueueFull) as exc:
                self.log(f"control channel error={type(exc).__name__}")
                self.channel.close()

        try:
            await pc.setLocalDescription(await pc.createOffer())
            self.log("Codex thread/start")
            thread = await self.client.thread()
            self.client.events[thread] = self.queue
            prompt = (
                "Общайся естественно и кратко на русском языке. Для явной просьбы завершить беседу или прощания "
                "сразу, первым действием, делегируй Codex вызов end_conversation. "
                "Передай точные слова пользователя. Например, «Заверши разговор» и «Ну всё, спасибо, пока» "
                "требуют немедленной делегации. Не отвечай голосом и не обещай завершение. "
                "Не делегируй отдельные Стоп и Хватит, цитаты, отрицания, команды устройствам "
                "или любые другие запросы. "
                "Не утверждай, что изменил состояние дома. "
            )
            if self.home:
                prompt += (
                    "Прямые команды включения и выключения света обрабатывает "
                    "Home Assistant. Дождись его голосового результата, не дублируй ответ."
                )
            else:
                prompt += "Управление домом отключено."
            self.log("Codex realtime/start")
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
                    cause = (
                        "cancelled"
                        if self.track.cancelled()
                        else type(self.track.exception()).__name__
                    )
                    self.log(f"audio track stopped cause={cause}")
                    raise ConnectionError
                now = monotonic()
                if self.greeting_until and now >= self.greeting_until:
                    self.greeting_until = 0
                    if not self.busy:
                        self.log("greeting timeout: no output audio")
                if self.tail and now >= self.tail:
                    await self.finish()
                if self.channel.readyState == "open":
                    if not connected:
                        self.last = now
                    connected = True
                elif connected or now > deadline:
                    self.log(
                        f"channel {'lost' if connected else 'timeout'} state={self.channel.readyState}"
                    )
                    raise ConnectionError
                if connected and self.idle(now) and self.queue.empty():
                    self.log("idle timeout")
                    break
                try:
                    kind, args = await asyncio.wait_for(
                        self.queue.get(), 0.05 if self.tail else 0.5
                    )
                except TimeoutError:
                    continue
                if kind == "started":
                    self.log("Codex realtime started")
                    self.started = True
                    self.maybe_greet(thread)
                elif kind == "sdp":
                    self.log("WebRTC SDP answer received")
                    await pc.setRemoteDescription(
                        RTCSessionDescription(args["sdp"], "answer")
                    )
                elif kind == "control":
                    await self.event(args)
                elif kind == "transcript/delta" and args.get("role") in (
                    "user",
                    "input",
                ):
                    self.busy = True
                    self.last = monotonic()
                elif kind == "transcript/done" and args.get("role") in (
                    "user",
                    "input",
                ):
                    self.log("user speech completed")
                    self.transcript(args.get("text"))
                elif (
                    kind == "itemAdded"
                    and args["item"].get("type") == "handoff_request"
                ):
                    item = args["item"]
                    key = item.get("handoff_id")
                    text = item.get("input_transcript")
                    self.log("Realtime handoff received")
                    if (isinstance(key, str) and key and key not in self.handoffs
                            and isinstance(text, str) and 0 < len(text.strip()) <= 1024
                            and (self.delegation is None or self.delegation.done())):
                        self.handoffs.add(key)
                        self.log("end_conversation decision started")
                        self.delegation = asyncio.create_task(
                            self.delegate(text, self.generation)
                        )
                    else:
                        self.log("handoff ignored: invalid, duplicate or busy")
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
                elif kind == "end" and args == self.generation:
                    self.log("end_conversation accepted")
                    break
                elif kind in ("error", "closed"):
                    self.log(f"Codex realtime {kind} reason={reason(args)}")
                    raise ConnectionError
                elif kind == "rtc_failed":
                    self.log("WebRTC connection failed")
                    raise ConnectionError
            self.active = False
            await self.play(b"\2")
        finally:
            if thread:
                self.client.events.pop(thread, None)
            self.log("session cleanup")
            self.busy = True
            for task in (self.greet_task, self.track, self.action, self.delegation):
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
