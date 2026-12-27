#!/bin/bash
# CI coverage for low-power x86 hosts. Only the conversation bridge runs
# under emulation. The model and the house are the same as in test_gigaedge.
set -euo pipefail
image=${1:?image required}
state=${2:?model cache required}
fixture=${3:?virtual house required}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
emulator=$(command -v qemu-x86_64-static || true)
if [[ -z "$emulator" ]]; then
  (
    cd "$work"
    sudo apt-get -qq -o Acquire::Retries=3 update
    apt-get -qq -o Acquire::Retries=3 download qemu-user-static
    dpkg-deb --extract qemu-user-static_*.deb .
  )
  emulator="$work/usr/bin/qemu-x86_64-static"
fi
test -x "$emulator"
docker run --init --rm --network none --ulimit core=0 --memory=3g \
  -v "$emulator:/probe/qemu:ro" -v "$state:/data:ro" -v "$fixture:/fixture:ro" \
  -v "$PWD/tests:/tests:ro" --entrypoint python "$image" /tests/agent_cpu.py
