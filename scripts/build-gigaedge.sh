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
test "$(git -C "$sdk" rev-parse HEAD)" = 2b6ffad3c4f07be7a1447f267c1e12009698c6eb
mkdir -p "$out"
docker run --rm -e "SDK_OS=$sdk_os" -v "$sdk:/sdk" -v "$PWD/native/gigaedge:/bridge:ro" -v "$out:/out" \
  mirror.gcr.io/library/python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 \
  bash -euxo pipefail -c '
    apt-get update
    apt-get install -y --no-install-recommends build-essential git curl ca-certificates ninja-build pkg-config autoconf automake libtool unzip zip xz-utils patch libssl-dev libcurl4-openssl-dev
    python -m pip install --no-cache-dir cmake==3.31.6
    git config --global --add safe.directory /sdk
    cd /sdk
    test "$(git rev-parse HEAD)" = 2b6ffad3c4f07be7a1447f267c1e12009698c6eb
    # GCC 12 ICE in KleidiAI on ARM64; generic ARMv8 kernels work on older HA hosts.
    # Generic x86 SIMD baseline also supports pre-AVX2 low-power devices.
    sed -i "s/-DGGML_CPU_KLEIDIAI=ON/-DGGML_CPU_KLEIDIAI=OFF/g; s/-DGGML_AVX=ON/-DGGML_AVX=OFF/g; s/-DGGML_AVX2=ON/-DGGML_AVX2=OFF/g; s/-DGGML_FMA=ON/-DGGML_FMA=OFF/g; s/-DGGML_F16C=ON/-DGGML_F16C=OFF/g" tools/dependencies/CMakeLists.txt
    bash tools/scripts/build_giga_edge.sh --target-os "$SDK_OS" --preset /bridge/preset.cmake --build-dir /sdk/build-pulsar --deps-only --jobs 4 --skip-tests --llama-cpp-preset portable --no-build-curl
    touch /sdk/build-pulsar/.pulsar-deps-ok
    # This runs on the target architecture, not a cross-compiler host.
    # The upstream ARM cross toolchain restricts CMake to the SDK sysroot and
    # incorrectly hides system libcurl development files on native ARM runners.
    pkg-config --atleast-version=7.87 libcurl
    cmake -S /bridge -B /sdk/build-pulsar/bridge -DCMAKE_BUILD_TYPE=Release
    cmake --build /sdk/build-pulsar/bridge -j4 --target pulsar-gigaedge-tts pulsar-gigaedge-conversation
    for name in pulsar-gigaedge-tts pulsar-gigaedge-conversation; do
      install -m755 "/sdk/build-pulsar/bridge/$name" /out/
      ldd "/out/$name" | tee "/out/$name.ldd"
      ! grep -F "not found" "/out/$name.ldd"
      strip "/out/$name"
    done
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
