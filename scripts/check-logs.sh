#!/bin/bash
set -euo pipefail
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
docker logs "$1" >"$tmp" 2>&1
cat "$tmp"
if grep -Eq '([[:alpha:]]+Warning:|invalid escape sequence|Traceback \(most recent call last\)|WARNING:|ERROR:|CRITICAL:|общий конвейер не готов)' "$tmp"; then
  echo '::error::В журнале приложения обнаружено предупреждение или ошибка'
  exit 1
fi
# An STT-only service never initializes either voice or the text pipeline.
if [[ ${2:-} == --stt-only ]]; then
  echo 'STT log OK'
  exit 0
fi
if ! grep -Fq 'Активный режим звука [' "$tmp"; then
  echo '::error::В журнале отсутствует подтверждение режима звука'
  exit 1
fi
if ! grep -Fxq 'SHARED_FRONTEND_READY' "$tmp"; then
  echo '::error::Общий текстовый конвейер не подтвердил готовность (SHARED_FRONTEND_READY)'
  exit 1
fi
echo 'Runtime log OK'
