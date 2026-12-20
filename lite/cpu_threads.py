"""Shared sequential CPU options for Piper. Silero always uses one thread."""

import os

import onnxruntime as ort


def install():
    base = ort.SessionOptions
    n = int(os.getenv("TTS_THREADS", "1"))
    if getattr(base, "_lite", False):
        return n

    class Options(base):
        _lite = True

        def __init__(self):
            super().__init__()
            self.intra_op_num_threads = n
            self.inter_op_num_threads = 1
            self.enable_mem_pattern = False
            self.enable_cpu_mem_arena = False
            self.add_session_config_entry("session.intra_op.allow_spinning", "0")

    ort.SessionOptions = Options
    return n
