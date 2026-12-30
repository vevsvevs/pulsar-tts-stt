#!/bin/bash
# Exercise the split push/activate path with no network or container runtime.
set -euo pipefail
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/scripts" "$tmp/tested"
cp scripts/{push-tested,stage,check-index}.sh "$tmp/scripts/"
cd "$tmp"
echo 'cp image.txt activated' > scripts/activate-dev.sh
export GITHUB_ACTOR=test GH_TOKEN=fake GITHUB_STEP_SUMMARY="$tmp/summary"
export IMAGE=ghcr.io/vevsvevs/pulsar-tts-stt VERSION=1.1.3 REV=$(printf '%040d' 1)
export amd64=sha256:$(printf '%064d' 2) arm64=sha256:$(printf '%064d' 3) index=sha256:$(printf '%064d' 4)

docker() {
  local platform
  case "$*" in
    login*) cat >/dev/null ;;
    logout*) ;;
    inspect*Architecture*) echo "$ARCH" ;;
    inspect*revision*) echo "${LOCAL_REV:-$REV}" ;;
    inspect*version*) echo "$VERSION" ;;
    tag*) test "$3" = "$IMAGE:rc-$REV-$ARCH" ;;
    push*)
      test "$2" = "$IMAGE:rc-$REV-$ARCH" || return 1
      echo "rc-$REV-$ARCH: digest: ${!ARCH} size: 10142" ;;
    "buildx imagetools inspect $IMAGE@"*" --format {{json .Image}}")
      case "$4" in
        "$IMAGE@$amd64") platform=amd64 ;;
        "$IMAGE@$arm64") platform=arm64 ;;
        *) return 1 ;;
      esac
      jq -n --arg arch "$platform" --arg rev "${REMOTE_REV:-$REV}" --arg v "${REMOTE_VERSION:-$VERSION}" '
        {os:"linux",architecture:$arch,config:{Labels:{"org.opencontainers.image.revision":$rev,
          "org.opencontainers.image.version":$v}}}' ;;
    "buildx imagetools create -t $IMAGE:rc-$REV $IMAGE@$amd64 $IMAGE@$arm64") ;;
    "buildx imagetools inspect $IMAGE:rc-$REV") echo "Digest: $index" ;;
    "buildx imagetools inspect --raw $IMAGE@$index")
      jq -n --arg a "${INDEX_AMD:-$amd64}" --arg b "${INDEX_ARM:-$arm64}" '
        {manifests:[{digest:$b,platform:{os:"linux",architecture:"arm64"}},
                    {digest:$a,platform:{os:"linux",architecture:"amd64"}}]}' ;;
    *) echo "Unexpected docker $*" >&2; return 2 ;;
  esac
}
export -f docker
reject() {
  rm -f activated
  if "$@" >/dev/null 2>&1 || [[ -e activated ]]; then
    echo "Unexpectedly accepted: $*" >&2; exit 1
  fi
}
for arch in amd64 arm64; do
  mkdir release
  ARCH=$arch LOCAL_REV=stale reject bash scripts/push-tested.sh
  ARCH=$arch bash scripts/push-tested.sh
  test "$(cat release/digest.txt)" = "${!arch}"
  echo "## $VERSION" > release/changes.md
  mv release "tested/$arch"
done
export MODE=ui SUITES=ui
reject bash scripts/stage.sh
echo ui > tested/amd64/suites.txt
echo agent > tested/arm64/suites.txt
reject bash scripts/stage.sh
echo ui > tested/arm64/suites.txt
REMOTE_REV=other reject bash scripts/stage.sh
REMOTE_VERSION=1.1.2 reject bash scripts/stage.sh
INDEX_AMD=$arm64 INDEX_ARM=$amd64 reject bash scripts/stage.sh
echo "latest" > tested/arm64/digest.txt
reject bash scripts/stage.sh
echo "$amd64" > tested/arm64/digest.txt
reject bash scripts/stage.sh
echo "$arm64" > tested/arm64/digest.txt
SUITES=all MODE=runtime reject bash scripts/stage.sh
bash scripts/stage.sh
grep -Fxq "$IMAGE@$index" activated
grep -Fxq "## $VERSION" summary
for arch in amd64 arm64; do
  echo '| memory |' > "tested/$arch/memory.md"
  echo '{}' > "tested/$arch/representations.json"
  echo "$arch" > "tested/$arch/stress.txt"
done
SUITES=none reject bash scripts/stage.sh
export MODE=runtime SUITES=agent
for arch in amd64 arm64; do echo agent > "tested/$arch/suites.txt"; done
bash scripts/stage.sh
echo 'cp tested/arm64/suites.txt reused' > scripts/reuse-catalog.sh
MODE=docs bash scripts/stage.sh
test "$(cat reused)" = agent
export MODE=full SUITES=all
for arch in amd64 arm64; do echo all > "tested/$arch/suites.txt"; done
reject bash scripts/stage.sh
reject bash scripts/stage.sh
cp tested/{amd64,arm64}/stress.txt
bash scripts/stage.sh
grep -Fq '| arm64 · memory |' summary
grep -Fq '| amd64 · memory |' summary
MODE=runtime bash scripts/stage.sh
echo 'Tested digests, registry metadata, index mapping and reports OK'
