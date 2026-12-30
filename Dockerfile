FROM ghcr.io/vevsvevs/pulsar-tts-stt@sha256:6cae5d5c3b7b0db8af0b967bb8434a972bd006ce13a58c13ca2f1d0c446bdfdf

# Dev runs on the last verified multi-architecture image. Keep the bundled
# models, their manifests and native libraries together until the next full build.
ENV PULSAR_CHANNEL=dev PULSAR_BUILD_REVISION=""
WORKDIR /app
# Replace the whole code set so deletions in Git also take effect on Rebuild.
RUN --network=none rm -f ./*.py ./*.pyc ./*.html && rm -rf ./__pycache__
COPY runtime/*.py runtime/gigaam_catalog.json runtime/gigaedge_core.yaml \
     lite/boot.py lite/cpu_threads.py lite/resampler.py lite/output_mode.py ./
RUN --network=none python -I -m compileall --invalidation-mode checked-hash -q /app
# Interface edits invalidate only this step, not the compiled Python modules.
RUN --network=none --mount=type=bind,target=/src \
    set -eu; export LC_ALL=C; \
    cp /src/runtime/monitor.html /src/runtime/settings.html ./; \
    cp /src/config.yaml /usr/share/doc/pulsar-tts-stt/config.yaml; \
    sha256sum ./*.py ./*.html gigaam_catalog.json gigaedge_core.yaml /src/config.yaml > /tmp/overlay.sha256; \
    sha256sum /tmp/overlay.sha256 | cut -d' ' -f1 > .dev-revision; \
    rm /tmp/overlay.sha256
