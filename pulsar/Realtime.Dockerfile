FROM ghcr.io/vevsvevs/pulsar-tts-stt:1.0.1
COPY live/requirements.txt /opt/live/
RUN python -m pip install --no-cache-dir --only-binary=:all: -r /opt/live/requirements.txt && python -m pip check
COPY live/install.py /opt/live/
RUN python /opt/live/install.py && codex --version
COPY live/ /opt/live/
LABEL io.hass.version="1.0.1-rt.1" org.opencontainers.image.title="Pulsar Companion Realtime"
ENTRYPOINT ["python", "/opt/live/start.py"]
