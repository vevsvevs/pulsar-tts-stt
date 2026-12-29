"""Memory reclamation and private idle commands for speech workers."""

import asyncio
import ctypes
import gc

from model_ready import ready_path


_trim = getattr(ctypes.CDLL(None), "malloc_trim", None)
if _trim is not None:
    _trim.argtypes = [ctypes.c_size_t]
    _trim.restype = ctypes.c_int


def trim():
    """Return free heap pages without evicting any live objects."""
    if _trim is not None:
        _trim(0)


def release():
    """Call only after dropping the last model references on an idle worker."""
    gc.collect()
    trim()


def with_unload(base, socket, unload, resume=None):
    """Only private Wyoming workers receive one-shot model commands."""
    from wyoming.event import Event

    clients = set()

    class ManagedHandler(base):
        _request_started = False

        async def run(self):
            task = asyncio.current_task()
            clients.add(task)
            try:
                await super().run()
            finally:
                clients.discard(task)

        async def handle_event(self, event):
            if event.type not in ("pulsar-unload", "pulsar-resume"):
                self._request_started = True
                return await super().handle_event(event)
            if self._request_started or event.data or event.payload:
                return False
            # The gateway holds the worker lock until we acknowledge. If a
            # client disconnected early, its private handler can still be
            # finishing inference or draining the last buffered frames.
            draining = clients - {asyncio.current_task()}
            if draining:
                await asyncio.wait(draining)
            if event.type == "pulsar-unload":
                await unload()
                ready_path(socket).unlink(missing_ok=True)
                await self.write_event(Event(type="pulsar-unloaded"))
            elif resume is not None:
                await resume()
                await self.write_event(Event(type="pulsar-ready"))
            return False

    return ManagedHandler
