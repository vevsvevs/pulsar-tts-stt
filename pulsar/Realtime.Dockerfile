FROM ghcr.io/vevsvevs/pulsar-tts-stt:1.0.1@sha256:bf1e48df171d494b63ca3cf688d618a2cf7d5fbd3ab62bdb309851f5bb83b3f6
COPY live/requirements.txt /opt/live/
RUN python -m pip install --no-cache-dir --only-binary=:all: -r /opt/live/requirements.txt && python -m pip check
COPY live/install.py /opt/live/
RUN python /opt/live/install.py && codex --version
COPY live/ /opt/live/
COPY live/identity.py /app/identity.py
RUN grep -Fq 'class LocalHandler(server.PiperEventHandler):' /app/run.py && \
    sed -i '/class LocalHandler(server.PiperEventHandler):/a\        async def write_event(self, event):\n            from identity import identify\n            await super().write_event(identify(event))' /app/run.py && \
    python -m py_compile /app/run.py
LABEL io.hass.version="1.0.1-rt.7" org.opencontainers.image.title="Pulsar Companion Realtime"
ENTRYPOINT ["python", "/opt/live/start.py"]
