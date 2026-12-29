"""Bounded PCM pre-roll. Store only timing statistics across TTS worker restarts."""
from dataclasses import dataclass


@dataclass
class History:
    requests: int = 0
    deficit: float = 0.
    pace: float = 0.

    def observe(self, seconds, deficit, pace):
        if seconds < .25:
            return
        self.requests += 1
        self.deficit = min(1.75, max(self.deficit * .50, deficit))
        self.pace = min(3., max(self.pace * .55, pace))


class PreRoll:
    # Never wait for more than this much audio or wall time, even while the
    # upstream conversation is still producing text for a later sentence.
    CAP = 1.8
    WAIT = 2.
    MAX_BYTES = 192000

    def __init__(self, history):
        self.history = history
        self.buffer = []
        self.bytes = 0
        self.audio = self.deficit = self.waited = self.previous = 0.
        self.first = self.last = self.deadline = None
        self.open = False
        self.fast = history.requests and history.deficit < .02 and history.pace < .72

    def push(self, event, now):
        data = event.data or {}
        size = len(event.payload or b'')
        if (data.get('rate') not in (22050, 24000, 48000) or data.get('channels',1) != 1
                or data.get('width',2) != 2 or not size or size > self.MAX_BYTES):
            return self.release(now) + [event]
        duration = size / (2 * data['rate'])
        if self.first is None:
            self.first = now
            self.deadline = now + (self.WAIT if self.history.deficit > .05 else .25)
        elapsed = now - self.first
        self.deficit = max(self.deficit, elapsed - self.audio)
        self.previous = self.audio
        self.audio += duration
        self.last = now
        if self.open:
            return [event]
        self.buffer.append(event)
        self.bytes += size
        if self.fast or self.bytes >= self.MAX_BYTES or self.audio >= self.CAP:
            return self.release(now)
        if not self.previous:
            return []
        # A single SDK packet can split into two almost simultaneous
        # Wyoming frames. On a first request, sample one more interval
        # before treating this as evidence that the generator is fast.
        if (not self.history.requests and len(self.buffer) == 2
                and elapsed < .005 and self.audio <= .25):
            return []
        # The first block may include a cold start. Only inter-arrival times
        # and already produced PCM enter the estimate of steady-state speed.
        pace = elapsed / self.previous
        target = 0.
        if self.history.deficit >= .02 or self.deficit > .02 or pace > .8:
            delay = max(self.history.deficit, self.deficit, 0.)
            target = min(self.CAP, max(.35, delay * 1.5 + .15))
            if pace > 1.05 or self.history.pace > 1.05:
                target = self.CAP
            self.deadline = self.first + self.WAIT
        if self.audio >= target or now >= self.deadline:
            return self.release(now)
        return []

    def release(self, now):
        frames, self.buffer = self.buffer, []
        self.deadline = None
        if frames:
            self.waited = now - self.first
        self.open = True
        return frames

    def finish(self):
        if self.previous and self.first is not None:
            self.history.observe(self.audio, self.deficit, (self.last - self.first) / self.previous)
