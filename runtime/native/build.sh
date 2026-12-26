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
    python -c 'import json,sys; p=json.load(open(sys.argv[1])); print("\n".join(p[n]["sha"]+"  "+n+".tar.gz" for n in ("piper","espeak")))' "$native_dir/../../lite/sources.json" | sha256sum --check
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
