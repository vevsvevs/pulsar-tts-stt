#!/bin/bash
# Keep the pulled layers on the native runner so docker push can reuse them.
set -euo pipefail
[[ $MODE == ui || $MODE == runtime ]]
[[ $PARENT_IMAGE == "$IMAGE"@sha256:* && ${PARENT_IMAGE#*@sha256:} =~ ^[0-9a-f]{64}$ ]]
[[ $PARENT_REVISION =~ ^[0-9a-f]{40}$ && $REV =~ ^[0-9a-f]{40}$ ]]
docker pull --platform "linux/$ARCH" "$PARENT_IMAGE"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$PARENT_IMAGE")" = "$PARENT_REVISION"
test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$PARENT_IMAGE")" = "$VERSION"
# A local name avoids re-resolving a multi-platform digest on the default builder.
docker tag "$PARENT_IMAGE" pulsar-base:verified
docker buildx build --builder default --pull=false --load --target "$MODE" \
  --build-arg PARENT=pulsar-base:verified --build-arg REVISION="$REV" \
  -t "$IMAGE:$VERSION" -f scripts/overlay.Dockerfile .
docker image inspect "$PARENT_IMAGE" "$IMAGE:$VERSION" |
  jq -e --arg arch "$ARCH" --arg hass "$HASS_ARCH" --arg rev "$REV" --arg mode "$MODE" '
    .[0] as $base | .[1] as $new | ($base.RootFS.Layers | length) as $n |
    $new.Architecture==$arch and $new.Config.Labels["io.hass.arch"]==$hass and
    $new.Config.Labels["org.opencontainers.image.revision"]==$rev and
    $new.Config.Entrypoint==$base.Config.Entrypoint and
    ($new.Config.Env | index("PULSAR_BUILD_REVISION="+$rev)) != null and
    $new.RootFS.Layers[:$n]==$base.RootFS.Layers and
    ($new.RootFS.Layers | length) <= ($n + (if $mode=="ui" then 1 else 2 end))'
