# The same .dockerignore as the Home Assistant Dev build. Preserve the stable
# entrypoint, channel, configuration, version, native code and model layers.
ARG PARENT
FROM ${PARENT} AS verified
ARG REVISION
ENV PULSAR_BUILD_REVISION="${REVISION}"
LABEL org.opencontainers.image.revision="${REVISION}"

FROM verified AS runtime
RUN --network=none --mount=type=bind,target=/src \
    set -eu; cd /app; \
    rm -f ./*.py ./*.pyc; rm -rf ./__pycache__; \
    cp /src/runtime/*.py ./; \
    for file in boot.py cpu_threads.py resampler.py output_mode.py; do \
        cp "/src/lite/$file" ./; \
        cp "/src/lite/$file" /usr/share/doc/pulsar-tts-stt/lite/; \
    done; \
    python -I -m compileall --invalidation-mode checked-hash -q /app; \
    python /usr/share/doc/pulsar-tts-stt/lite/check_resampler.py; \
    for mode in ORIGINAL RESAMPLE; do \
        python -P -c 'import runpy; runpy.run_path("/usr/share/doc/pulsar-tts-stt/lite/check_output.py")' "$mode"; \
    done
COPY runtime/monitor.html runtime/settings.html /app/

FROM verified AS ui
COPY runtime/monitor.html runtime/settings.html /app/
