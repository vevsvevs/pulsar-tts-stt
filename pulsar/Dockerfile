# syntax=docker/dockerfile:1
ARG TARGETARCH
ARG PYTHON_BASE=mirror.gcr.io/library/python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
ARG ALISA_SOURCE=alisa
ARG EDGE_SOURCE=edge
ARG STRESS_SOURCE=stress
ARG EDGE_PARENT_TIME=0
ARG STRESS_PARENT_TIME=0
FROM ${PYTHON_BASE} AS python

FROM python AS voice
COPY tools/prepare.py /tools/
COPY voices/alisa/manifest.json voices/alisa/SHA256SUMS /voices/alisa/
COPY lite/install_voice.py /tools/
COPY build/pulsar-alisa-*.tar.gz /build/
RUN --network=none python /tools/install_voice.py && find /bundle -exec touch -d @0 {} +
FROM scratch AS alisa
COPY --from=voice /bundle/ /

FROM python AS edge
COPY runtime/gigaedge_models.json runtime/gigaedge_models.py lite/bake_edge.py /tools/
RUN python /tools/bake_edge.py && find /opt/gigaedge -exec touch -d @0 {} +

FROM python AS conversation
COPY runtime/gigaedge_models.json runtime/gigaedge_models.py lite/bake_conversation.py /tools/
RUN python /tools/bake_conversation.py && mkdir -p /bundle/opt && mv /opt/gigaedge /bundle/opt/ && find /bundle -exec touch -d @0 {} +

FROM python AS giga-text
COPY runtime/gigaedge_models.json runtime/gigaedge_models.py runtime/frontend_contract.py lite/bake_text.py /tools/
RUN python /tools/bake_text.py gigaedge && mkdir -p /bundle/opt && mv /opt/gigaedge /bundle/opt/ && find /bundle -exec touch -d @0 {} +

FROM python AS ru-text
COPY runtime/ruaccent_models.json runtime/ruaccent_models.py runtime/gigaedge_models.py lite/bake_text.py /tools/
RUN python /tools/bake_text.py ruaccent && mkdir -p /bundle/opt && mv /opt/ruaccent /bundle/opt/ && find /bundle -exec touch -d @0 {} +

FROM python AS builder
ARG TARGETARCH
WORKDIR /src
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY requirements/ requirements/
RUN python -m pip install --require-hashes -r requirements/build.lock && \
    python -m pip install --prefix /stage --no-compile --ignore-installed --no-build-isolation \
    --require-hashes -r "requirements/runtime-${TARGETARCH}.lock"
ARG APT_FINGERPRINT
RUN echo "$APT_FINGERPRINT" >/dev/null && apt-get update && apt-get -y upgrade && apt-get install -y --no-install-recommends build-essential patch libsonic-dev
COPY runtime/native/ runtime/native/
COPY lite/sources.json lite/sources.json
COPY build/sources/piper.tar.gz build/sources/espeak.tar.gz build/sources/
RUN --network=none set -eu; dest=/stage/lib/python3.12/site-packages/piper; \
    if [ -d "$dest"_tts ]; then test -f "$(find "$dest"_tts -name 'espeakbridge*.so' -print -quit)"; else rm "$dest"/espeakbridge*.so; CMAKE_BUILD_PARALLEL_LEVEL=4 sh runtime/native/build.sh "$dest"; fi
FROM builder AS stress
COPY lite/convert.lock ./
RUN python -m pip install --no-deps --require-hashes -r convert.lock
COPY lite/export.py lite/compare.py lite/backend.py tests/phrases.txt ./
ENV PYTHONPATH=/stage/lib/python3.12/site-packages
RUN --network=none python export.py /opt/stress && cp backend.py compare.py /opt/stress/ && python /opt/stress/compare.py phrases.txt && rm /opt/stress/backend.py /opt/stress/compare.py && \
    cp backend.py /opt/stress/silero_stress.py && \
    cd /stage/lib/python3.12/site-packages && \
    cp silero_stress-*.dist-info/licenses/LICENSE /opt/stress/LICENSE && \
    rm -rf /opt/stress/__pycache__ && find /opt/stress -exec touch -d @0 {} +

FROM builder AS runtime-env
RUN --network=none cd /stage/lib/python3.12/site-packages && \
    rm -rf torch torch-* torchgen functorch silero_stress silero_stress-* sympy* mpmath* networkx* fsspec* jinja2* markupsafe* filelock* /stage/bin/torch*

# CI can select each unchanged directory from the previous verified image by digest.
FROM $ALISA_SOURCE AS alisa-src
FROM $EDGE_SOURCE AS edge-src
FROM $STRESS_SOURCE AS stress-src

# COPY --link to /opt/subdir/ implicitly timestamps /opt at build time.
# Include the parent explicitly, keeping the previous timestamp for unchanged
# bundles and using the Unix epoch for newly baked models.
FROM python AS edge-layer
ARG EDGE_PARENT_TIME
RUN --network=none --mount=from=edge-src,source=/opt/gigaedge/tts,target=/model \
    mkdir -p /bundle/opt/gigaedge && cp -a /model /bundle/opt/gigaedge/tts && \
    rm -rf /bundle/opt/gigaedge/tts/model/text && find /bundle/opt/gigaedge -exec touch -d @0 {} + && touch -d "@$EDGE_PARENT_TIME" /bundle/opt
FROM python AS stress-layer
ARG STRESS_PARENT_TIME
RUN --network=none --mount=from=stress-src,source=/opt/stress,target=/model \
    mkdir -p /bundle/opt && cp -a /model /bundle/opt/stress && touch -d "@$STRESS_PARENT_TIME" /bundle/opt

FROM python
COPY --from=alisa-src --link /voice/ /voice/
COPY --from=edge-layer --link /bundle/ /
COPY --from=stress-layer --link /bundle/ /
COPY --from=giga-text --link /bundle/ /
COPY --from=ru-text --link /bundle/ /
COPY --from=conversation --link /bundle/ /
COPY --from=alisa-src --link /usr/share/doc/pulsar-tts-stt/alisa/ /usr/share/doc/pulsar-tts-stt/alisa/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app:/opt/stress OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MALLOC_ARENA_MAX=2 HOME=/tmp
WORKDIR /usr/share/doc/pulsar-tts-stt
COPY --from=runtime-env --link /stage/ /usr/local/
COPY lite/fix_ipa.py lite/
RUN --network=none python lite/fix_ipa.py && python -W error::SyntaxWarning -c "import eng_to_ipa"
ARG APT_FINGERPRINT
RUN echo "$APT_FINGERPRINT" >/dev/null && apt-get update && apt-get -y upgrade && apt-get install -y --no-install-recommends libcurl4 libgomp1 libstdc++6 && rm -rf /var/lib/apt/lists/* && dpkg-query -W -f='${binary:Package}\t${source:Package}\t${source:Version}\n' > debian-sources.tsv
# Keep the compute libraries reusable across bridge/runtime-only changes.
COPY --link build/gigaedge/llm/ /usr/local/lib/pulsar-llm/
RUN --network=none cd /usr/local/lib/pulsar-llm && sha256sum -c SHA256SUMS
COPY build/gigaedge/pulsar-gigaedge-tts build/gigaedge/pulsar-gigaedge-conversation /usr/local/bin/
COPY build/gigaedge/licenses/ /usr/share/doc/pulsar-tts-stt/licenses/gigaedge/
COPY build/gigaedge/SHA256SUMS /usr/share/doc/pulsar-tts-stt/gigaedge-SHA256SUMS
RUN --network=none set -eu; notices=/usr/share/doc/pulsar-tts-stt/licenses/gigaedge/share; \
    test -s "$notices/llama.cpp/LICENSE"; \
    if [ "$(uname -m)" = aarch64 ]; then \
        test -s "$notices/kleidiai/LICENSE-Apache-2.0.txt"; \
        test -s "$notices/kleidiai/LICENSE-BSD-3-Clause.txt"; \
    fi; \
    cd /usr/local/bin && sha256sum -c /usr/share/doc/pulsar-tts-stt/gigaedge-SHA256SUMS && \
    for name in pulsar-gigaedge-tts pulsar-gigaedge-conversation; do \
       ldd "$name" | tee /tmp/gigaedge-ldd; if grep -F "not found" /tmp/gigaedge-ldd; then exit 1; fi; \
    done && rm /tmp/gigaedge-ldd
COPY LICENSE THIRD_PARTY_NOTICES pulsar/Dockerfile ./
COPY lite/ lite/
COPY voices/alisa/NOTICE ./MODEL-NOTICE
COPY licenses/ licenses/
COPY requirements/ requirements/
COPY runtime/native/ runtime/native/
COPY build/sources/piper.tar.gz build/sources/espeak.tar.gz build/sources/num2words.tar.gz build/sources/
COPY tools/prepare.py /tools/prepare.py
COPY voices/alisa/manifest.json voices/alisa/SHA256SUMS voices/alisa/user.txt /voices/alisa/
RUN --network=none --mount=type=bind,source=build/sources/mitrokun.tar.gz,target=/tmp/mitrokun.tar.gz \
    PYTHONPATH=/tools python /usr/share/doc/pulsar-tts-stt/lite/install_language.py
RUN --mount=type=bind,source=build/sources/mitrokun.tar.gz,target=/tmp/mitrokun.tar.gz \
    python lite/install_profiles.py --current /tmp/mitrokun.tar.gz
WORKDIR /app
COPY runtime/*.py runtime/gigaedge_models.json runtime/ruaccent_models.json runtime/gigaam_catalog.json runtime/gigaedge_core.yaml voices/alisa/manifest.json ./
COPY lite/boot.py lite/cpu_threads.py lite/resampler.py lite/output_mode.py ./
RUN --network=none \
    sed -n 's/^silero-stress==\([^ ]*\).*/\1/p' /usr/share/doc/pulsar-tts-stt/requirements/common.lock > stress.version && test -s stress.version
RUN --network=none python /usr/share/doc/pulsar-tts-stt/lite/check_resampler.py && \
    for mode in ORIGINAL RESAMPLE; do \
      python -P -c 'import runpy; runpy.run_path("/usr/share/doc/pulsar-tts-stt/lite/check_output.py")' "$mode" || exit 1; \
    done
RUN --network=none python -c "import importlib.util, silero_stress as s; assert importlib.util.find_spec('torch') is None; assert importlib.util.find_spec('nvidia') is None; assert s.load_accentor()('Домой.')"
RUN --network=none python -c "import gigaedge_models as e,ruaccent_models as r,json; assert e.check(e.BUNDLED,e.spec('tts')[2]); assert e.check(e.CONVERSATION,e.spec('function_calling')[2]); assert e.check(r.prepare(), r.validate(json.loads(r.LOCK.read_text()))[1])"
# Compile a small, measured set of speech imports. The source hash is checked
# on import and the runtime still cannot write bytecode into the container.
RUN --network=none python -P /usr/share/doc/pulsar-tts-stt/lite/compile_speech.py
ARG ALISA_KEY
ARG EDGE_KEY
ARG STRESS_KEY
ARG EDGE_PARENT_TIME
ARG STRESS_PARENT_TIME
LABEL io.pulsar.edge.parent-time="$EDGE_PARENT_TIME" io.pulsar.stress.parent-time="$STRESS_PARENT_TIME"
LABEL io.pulsar.alisa="$ALISA_KEY" io.pulsar.edge="$EDGE_KEY" io.pulsar.stress="$STRESS_KEY"
ARG VERSION
ARG REVISION
ENV PULSAR_BUILD_REVISION="${REVISION}"
ARG HASS_ARCH=amd64
ARG TARGETARCH
RUN case "$TARGETARCH/$HASS_ARCH" in amd64/amd64|arm64/aarch64) true ;; *) exit 1 ;; esac
LABEL io.hass.arch="${HASS_ARCH}" io.hass.type="app" io.hass.version="${VERSION}" \
    org.opencontainers.image.title="Pulsar TTS/STT" \
    org.opencontainers.image.description="Local Alisa / GigaEdge TTS, GigaAM v3/v4 STT and optional GigaEdge Conversation over Wyoming" \
    org.opencontainers.image.source="https://github.com/vevsvevs/pulsar-tts-stt" \
    org.opencontainers.image.version="${VERSION}" org.opencontainers.image.revision="${REVISION}"
WORKDIR /usr/share/doc/pulsar-tts-stt
COPY pulsar/stable.yaml ./config.yaml
RUN --network=none grep -Fx "version: \"$VERSION\"" config.yaml && test -n "$REVISION" && \
    dpkg-query -W -f='${binary:Package}\t${source:Package}\t${source:Version}\n' > debian-sources.tsv && \
    python -m pip check && python -m pip freeze --all > python-packages.txt
WORKDIR /app
COPY runtime/monitor.html runtime/settings.html ./
EXPOSE 10200/tcp 8099/tcp
ENTRYPOINT ["python", "/app/boot.py"]
