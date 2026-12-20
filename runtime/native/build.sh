#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
set -eu

if [ "$#" -ne 1 ]; then
    printf 'Использование: sh runtime/native/build.sh DEST_DIR\n' >&2
    exit 2
fi

native_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
sources_dir=$native_dir/../../build/sources

(
    cd -- "$sources_dir"
    sha256sum --check <<'EOF'
a7045b7ef4268d1088047c20a69ae447b552e579dacb42d3dc18f53576aa54ce  piper.tar.gz
7d8ebd78201923a443245362a928999977d1721c3eeba596eafc6ea8db7e243c  espeak.tar.gz
EOF
)

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM

mkdir -- "$work/piper" "$work/espeak"
tar -xzf "$sources_dir/piper.tar.gz" -C "$work/piper" --strip-components=1
tar -xzf "$sources_dir/espeak.tar.gz" -C "$work/espeak" --strip-components=1
patch --batch --forward --fuzz=0 -p1 -d "$work/piper" < "$native_dir/espeakbridge.patch"

cmake -S "$native_dir" -B "$work/build" -G 'Unix Makefiles' \
    -DCMAKE_BUILD_TYPE=Release \
    -DPIPER_SOURCE_DIR="$work/piper" \
    -DESPEAK_SOURCE_DIR="$work/espeak"
cmake --build "$work/build" --target espeakbridge
install -Dm755 -- "$work/build/espeakbridge.so" "$1/espeakbridge.so"
