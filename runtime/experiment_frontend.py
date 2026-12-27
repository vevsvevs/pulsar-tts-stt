"""Opt-in experimental text-only GigaEdge bridge for Alisa.

A separate child of Alisa's worker, stopped with the worker (PDEATHSIG in the
native executable); no GigaEdge acoustic model is opened in this mode.
"""
import os
import re
import select
import struct
import subprocess
import threading
import time

U32 = struct.Struct("<I")
READY = 0x47465431
VOWELS = "аеёиоуыэюяАЕЁИОУЫЭЮЯ"
ACUTE = re.compile(rf"([{VOWELS}])\u0301")
PLUS = re.compile(rf"\+([{VOWELS}])")


def sdk_spelling(text):
    """Preserve explicit combining accents through the Giga text pipeline."""
    return ACUTE.sub(lambda m: "+" + m[1], text)


def piper_spelling(text):
    """SDK's +vowel -> the acute convention used by the Alisa phonemizer."""
    return PLUS.sub(lambda m: m[1] if m[1] in "ёЁ" else m[1] + "\u0301", text)


class Frontend:
    def __init__(self, path, binary="/usr/local/bin/pulsar-gigaedge-tts", timeout=60, stages=None, threads=1):
        self.lock = threading.Lock()
        self.timeout = timeout
        if type(threads) is not int or not 1 <= threads <= 16:
            raise ValueError("Invalid frontend thread count")
        args = ([binary, "--frontend", str(path)] if stages is None else
                [binary, "--frontend-stages", str(path), stages])
        if threads != 1:
            args += [str(threads)]
        self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, close_fds=True)
        try:
            if self._uint(time.monotonic() + 180) != READY:
                raise RuntimeError("text frontend readiness failed")
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _remaining(deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("text frontend deadline")
        return remaining

    def _read(self, size, deadline):
        fd = self.process.stdout.fileno()
        data = bytearray()
        while len(data) < size:
            if not select.select([fd], [], [], self._remaining(deadline))[0]:
                raise TimeoutError("text frontend read")
            chunk = os.read(fd, size - len(data))
            if not chunk:
                raise RuntimeError("text frontend exited")
            data.extend(chunk)
        return bytes(data)

    def _uint(self, deadline):
        return U32.unpack(self._read(4, deadline))[0]

    def _write(self, data, deadline):
        fd = self.process.stdin.fileno()
        os.set_blocking(fd, False)
        data = memoryview(data)
        while data:
            if not select.select([], [fd], [], self._remaining(deadline))[1]:
                raise TimeoutError("text frontend write")
            try:
                written = os.write(fd, data)
            except BlockingIOError:
                continue
            if written <= 0:
                raise RuntimeError("text frontend write failed")
            data = data[written:]

    def normalize(self, text):
        return piper_spelling(self.transform(text))

    def transform(self, text, stage=""):
        data = (stage + sdk_spelling(text)).encode("utf-8")
        if not data:
            return ""
        if len(data) > (262144 if stage == "N" else 64000):
            raise ValueError("text frontend input too long")
        with self.lock:
            try:
                deadline = time.monotonic() + self.timeout
                self._write(U32.pack(len(data)) + data, deadline)
                n = self._uint(deadline)
                if n > 262144:
                    raise RuntimeError("text frontend failed")
                return self._read(n, deadline).decode("utf-8")
            except BaseException:
                self.close()
                raise

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()
