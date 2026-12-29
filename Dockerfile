FROM ghcr.io/vevsvevs/pulsar-tts-stt@sha256:6b1ade09905af5a80be68e177946857bf2e874173eda8231cca65f818ed5a644

# Dev runs on the last verified multi-architecture image. Keep the bundled
# models, their manifests and native libraries together until the next full build.
ENV PULSAR_CHANNEL=dev PULSAR_BUILD_REVISION=""
WORKDIR /app
# Replace the whole code set so deletions in Git also take effect on Rebuild.
RUN --network=none --mount=type=bind,target=/src \
    set -eu; export LC_ALL=C; \
    rm -f ./*.py ./*.pyc ./*.html; rm -rf ./__pycache__; \
    cp /src/runtime/*.py /src/runtime/gigaam_catalog.json /src/runtime/gigaedge_core.yaml \
       /src/runtime/monitor.html /src/runtime/settings.html \
       /src/lite/boot.py /src/lite/cpu_threads.py /src/lite/resampler.py /src/lite/output_mode.py ./; \
    cp /src/config.yaml /usr/share/doc/pulsar-tts-stt/config.yaml; \
    python -I -m compileall --invalidation-mode checked-hash -q /app; \
    sha256sum ./*.py ./*.html gigaam_catalog.json gigaedge_core.yaml /src/config.yaml > /tmp/overlay.sha256; \
    sha256sum /tmp/overlay.sha256 | cut -d' ' -f1 > .dev-revision; \
    rm /tmp/overlay.sha256
