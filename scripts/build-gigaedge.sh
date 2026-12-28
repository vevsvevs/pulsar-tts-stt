#!/bin/bash
# Build the original pinned SDK natively for our exact Bookworm CPU base.
# The resulting SDK bridges are private executables, not public services.
set -euo pipefail
sdk=$(realpath "${1:?Pinned SDK checkout required}")
out=$(realpath -m "${2:-build/gigaedge}")
arch=$(uname -m)
case "$arch" in
  x86_64) sdk_os=linux_x86_64 ;;
  aarch64) sdk_os=linux_aarch64 ;;
  *) exit 1 ;;
esac
SDK_REV=$(python3 -c 'import json; print(json.load(open("lite/update_sources.json"))["sdk"]["revision"])')
BASE_IMAGE=$(python3 -c 'import json; x=json.load(open("lite/update_sources.json"))["python_base"]; print(x["tag"]+"@"+x["digest"])')
SDK_CMAKE=$(python3 -c 'import json; print(json.load(open("lite/update_sources.json"))["native_cmake"])')
test "$(git -C "$sdk" rev-parse HEAD)" = "$SDK_REV"
mkdir -p "$out"
docker run --rm -e STAGE="${PULSAR_NATIVE_STAGE:-all}" -e "SDK_OS=$sdk_os" -e SDK_REV="$SDK_REV" -e SDK_CMAKE="$SDK_CMAKE" -v "$sdk:/sdk" -v "$PWD/native/gigaedge:/bridge:ro" -v "$out:/out" \
  "$BASE_IMAGE" \
  bash -euxo pipefail -c '
    apt-get update
    apt-get -y upgrade
    apt-get install -y --no-install-recommends build-essential git curl ca-certificates ninja-build pkg-config autoconf automake libtool unzip zip xz-utils patch libssl-dev libcurl4-openssl-dev patchelf
    if [[ "$SDK_OS" == linux_aarch64 ]]; then apt-get install -y --no-install-recommends clang-19; fi
    python -m pip install --no-cache-dir "cmake==$SDK_CMAKE"
    export CMAKE_POLICY_VERSION_MINIMUM=3.5
    git config --global --add safe.directory /sdk
    cd /sdk
    test "$(git rev-parse HEAD)" = "$SDK_REV"
    if [[ "$STAGE" != link ]]; then
        python /bridge/portable_cpu.py /sdk "$SDK_OS"
        bash tools/scripts/build_giga_edge.sh --target-os "$SDK_OS" --preset /bridge/preset.cmake --build-dir /sdk/build-pulsar --deps-only --jobs 4 --skip-tests --llama-cpp-preset portable --no-build-curl
        if [[ "$SDK_OS" == linux_x86_64 ]]; then
            cache=$(find /sdk/build-pulsar -not -path "*/v3/*" -name CMakeCache.txt -exec grep -l "^GGML_SSE42:" {} \;)
            test -f "$cache"
            grep -Ex "GGML_SSE42:[^=]+=ON" "$cache"
            for flag in NATIVE BMI2 AVX AVX2 AVX512 AVX_VNNI FMA F16C; do
                grep -Ex "GGML_${flag}:[^=]+=OFF" "$cache"
            done
        fi
        if [[ "$SDK_OS" == linux_x86_64 ]]; then
            for flag in AVX AVX2 FMA F16C BMI2; do
                grep -Ex "GGML_${flag}:[^=]+=ON" /sdk/build-pulsar/v3/CMakeCache.txt
            done
        else
            grep -Er "^GGML_CPU_KLEIDIAI:[^=]+=ON$" --include=CMakeCache.txt build-pulsar
        fi
        downloads=/sdk/build-pulsar/downloads
        share=/sdk/build-pulsar/install/share
        install -Dm644 "$downloads/llama.cpp/LICENSE" "$share/llama.cpp/LICENSE"
        if [[ "$SDK_OS" == linux_aarch64 ]]; then
            # The pinned KleidiAI repository uses the REUSE LICENSES/ layout.
            for license in Apache-2.0 BSD-3-Clause; do
                install -Dm644 "$downloads/kleidiai/LICENSES/$license.txt" \
                    "$share/kleidiai/LICENSE-$license.txt"
            done
        fi
        touch /sdk/build-pulsar/.pulsar-deps-ok
        if [[ "$STAGE" == deps ]]; then exit 0; fi
    elif [[ "$SDK_OS" == linux_x86_64 ]]; then
        python /bridge/portable_cpu.py /sdk "$SDK_OS"
    fi
    test -f /sdk/build-pulsar/.pulsar-deps-ok
    python /bridge/modularize_sdk.py /sdk
    python /bridge/scene_cache.py /sdk
    python /bridge/install_compute.py /sdk/build-pulsar /out/llm
    # This runs on the target architecture, not a cross-compiler host.
    # The upstream ARM cross toolchain restricts CMake to the SDK sysroot and
    # incorrectly hides system libcurl development files on native ARM runners.
    pkg-config --atleast-version=7.87 libcurl
    cmake -S /bridge -B /sdk/build-pulsar/bridge -DCMAKE_BUILD_TYPE=Release
    cmake --build /sdk/build-pulsar/bridge -j4 --target pulsar-gigaedge-tts pulsar-gigaedge-conversation
    for name in pulsar-gigaedge-tts pulsar-gigaedge-conversation; do
      install -m755 "/sdk/build-pulsar/bridge/$name" /out/
      patchelf --force-rpath --set-rpath "\$ORIGIN/llm:\$ORIGIN/../lib/pulsar-llm" "/out/$name"
      ldd "/out/$name" | tee "/out/$name.ldd"
      if grep -F "not found" "/out/$name.ldd"; then exit 1; fi
      strip "/out/$name"
    done
    grep "libggml-cpu.*=> /out/llm/" /out/pulsar-gigaedge-conversation.ldd
    mkdir -p /out/licenses
    cp LICENSE /out/licenses/GigaEdge-SDK-MIT.txt
    # Preserve the SDK and dependency notices distributed with the built deps.
    find /sdk/build-pulsar/install -iname "*license*" -type f -print0 | while IFS= read -r -d "" f; do
       rel="${f#/sdk/build-pulsar/install/}"
       mkdir -p "/out/licenses/$(dirname "$rel")"
       cp "$f" "/out/licenses/$rel"
    done
    (cd /out && sha256sum pulsar-gigaedge-tts pulsar-gigaedge-conversation > SHA256SUMS)
    chmod -R a+rX /out
  '
