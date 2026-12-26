#!/bin/bash
set -euo pipefail
mkdir -p release
cmp tested/amd64/stress.txt tested/arm64/stress.txt
cmp tested/amd64/changes.md tested/arm64/changes.md
cp tested/amd64/changes.md release/
echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
refs=()
for arch in amd64 arm64; do
  docker load -i "tested/$arch/image.tar"
  src="$IMAGE:$VERSION"
  test "$(docker inspect --format '{{.Architecture}}' "$src")" = "$arch"
  test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$src")" = "$REV"
  test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$src")" = "$VERSION"
  tag="$IMAGE:rc-$REV-$arch"
  docker tag "$src" "$tag"
  for attempt in 1 2 3; do
    if docker push "$tag" 2>push.err | tee pushed; then
      cat push.err >&2
      break
    fi
    cat push.err >&2
    if (( attempt == 3 )) || ! grep -Eiq 'unknown blob|blob unknown|timeout|timed out|connection (reset|refused)|unexpected EOF|too many requests|429|5[0-9]{2} (Bad Gateway|Service Unavailable|Gateway Timeout|Internal Server Error)' push.err pushed; then
      exit 1
    fi
    echo "::warning::Не удалось отправить образ $arch. Повтор через $((attempt * 15)) с."
    sleep "$((attempt * 15))"
  done
  digest=$(awk '/digest: sha256:/ {print $3}' pushed)
  [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
  refs+=("$IMAGE@$digest")
  docker image rm "$src"
  sed "s/^| /| $arch · /" "tested/$arch/memory.md" >> release/memory.md
done
zip -j release/Audio.zip tested/amd64/audio/{lite,resample48,gigaedge-female-native,gigaedge-female-resample48,gigaedge-male-native,gigaedge-male-resample48}-0.wav
docker buildx imagetools create -t "$IMAGE:rc-$REV" "${refs[@]}"
docker logout ghcr.io
digest=$(docker buildx imagetools inspect "$IMAGE:rc-$REV" | awk '/^Digest:/ {print $2}')
[[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
bash scripts/check-index.sh "$IMAGE@$digest"
docker buildx imagetools inspect --raw "$IMAGE@$digest" | jq -r '.manifests[].digest' | sort > actual
printf '%s\n' "${refs[@]#*@}" | sort | cmp actual -
echo "$IMAGE@$digest" > image.txt
cat release/changes.md > notes
cat >>notes <<EOF

### Проверки

Проверены Pulsar STT (все модели GigaAM INT8 из каталога), переключение кэша и выгрузка по таймеру. Проверены оба голоса GigaEdge в обоих режимах, переключение Alisa ↔ GigaEdge с сохранением обоих процессов и переиспользование общего движка двух дикторов, отдельный Conversation Agent и операции штатного Assist API на изолированном тестовом виртуальном доме, автономный запуск с кэшем. Проверены независимое выключение движков, мониторинг и выгрузка TTS после простоя. Проверены шесть независимо выбираемых языковых блоков: 64 комбинации на каждой архитектуре в текстовом тесте; все три голоса, смена голоса с тем же общим процессом, выбор этапов и перезапуск из веб-интерфейса — на 14 репрезентативных конфигурациях. Проверки PCM не заменяют субъективную оценку произношения. Показатели ниже относятся к синтезу с выключенным STT.

Пройдены нативные сборки AMD64 и ARM64, сравнение Silero Stress с ONNX, два режима звука, загрузка с пустым хранилищем и запуск без сети. [Журнал и сравнение версий](https://github.com/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID).

Суммарный RSS процессов приложения на разных серверах GitHub Actions, МиБ (общие страницы могут учитываться несколько раз)

| Режим | При старте | После синтеза |
| --- | ---: | ---: |
EOF
cat release/memory.md >> notes
cat >> notes <<EOF

В Audio.zip одна и та же фраза для Alisa (lite), GigaEdge · женского и мужского голосов: исходная частота (Alisa 22 050 Гц, GigaEdge 24 000 Гц) и пересчёт до 48 000 Гц (resample48). Громкость и отсутствие перегрузки GigaEdge проверены на выходном PCM.

[Изменения исходников](https://github.com/$GITHUB_REPOSITORY/compare/$GITHUB_SHA...$REV)
EOF
bash scripts/beta.sh
if [[ ${BETA_ONLY:-false} == true ]]; then
  echo "Подтверждена публикация только беты; стабильный выпуск и его черновик не изменены." >> "$GITHUB_STEP_SUMMARY"
  exit 0
fi
api="repos/$GITHUB_REPOSITORY"
test "$(gh api "$api/commits/main" --jq .sha)" = "$GITHUB_SHA"
if [[ -n ${DRAFT_ID:-} ]]; then
  [[ $DRAFT_ID =~ ^[0-9]+$ ]]
  endpoint="$api/releases/$DRAFT_ID"
  gh api "$endpoint" | jq -e --arg old "$OLD_REV" --arg rev "$REV" --arg tag "v$VERSION" '
    .draft and (.target_commitish==$old or .target_commitish==$rev)
    and .tag_name==$tag and .author.login=="github-actions[bot]"'
  gh release upload "v$VERSION" --clobber release/Audio.zip
  # GitHub can reset a draft to untagged-* when PATCH omits tag_name.
  gh api -X PATCH "$endpoint" -f tag_name="v$VERSION" -f name="Pulsar TTS/STT $VERSION" \
    -f target_commitish="$REV" -F body=@notes -F draft=true |
    jq -er --arg rev "$REV" --arg tag "v$VERSION" '
      select(.draft and .target_commitish==$rev and .tag_name==$tag) | .html_url'
else
  gh release create "v$VERSION" --draft --target "$REV" --title "Pulsar TTS/STT $VERSION" --notes-file notes release/Audio.zip
fi
mkdir verify
gh release download "v$VERSION" -D verify -p Audio.zip
cmp release/Audio.zip verify/Audio.zip
echo "Draft assets verified"
if ! docker manifest inspect "$IMAGE@$digest" >/dev/null; then
  echo "::warning::Сделайте пакет pulsar-tts-stt публичным в настройках GHCR до публикации черновика."
fi
