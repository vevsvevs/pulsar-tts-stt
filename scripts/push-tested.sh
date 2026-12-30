#!/bin/bash
# Keep the tested image on its native runner. Only its immutable reference
# and the test reports travel to the job that activates both architectures.
set -euo pipefail
[[ $ARCH == amd64 || $ARCH == arm64 ]]
src="$IMAGE:$VERSION"
test "$(docker inspect --format '{{.Architecture}}' "$src")" = "$ARCH"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$src")" = "$REV"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$src")" = "$VERSION"
tag="$IMAGE:rc-$REV-$ARCH"
docker tag "$src" "$tag"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export DOCKER_CONFIG="$tmp"
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
for attempt in 1 2 3; do
  if docker push "$tag" 2>"$tmp/push.err" | tee "$tmp/pushed"; then
    cat "$tmp/push.err" >&2
    break
  fi
  cat "$tmp/push.err" >&2
  if (( attempt == 3 )) || ! grep -Eiq 'unknown blob|blob unknown|timeout|timed out|connection (reset|refused)|unexpected EOF|too many requests|429|5[0-9]{2} (Bad Gateway|Service Unavailable|Gateway Timeout|Internal Server Error)' "$tmp/push.err" "$tmp/pushed"; then
    exit 1
  fi
  echo "::warning::Не удалось отправить образ $ARCH. Повтор через $((attempt * 15)) с."
  sleep "$((attempt * 15))"
done
digest=$(awk '/digest: sha256:/ {print $3}' "$tmp/pushed")
[[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
echo "$digest" > release/digest.txt
