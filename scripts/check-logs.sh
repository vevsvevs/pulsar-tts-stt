#!/bin/bash
set -euo pipefail
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
docker logs "$1" >"$tmp" 2>&1
cat "$tmp"
if grep -Eq '([[:alpha:]]+Warning:|invalid escape sequence|Traceback \(most recent call last\)|WARNING:|ERROR:|CRITICAL:)' "$tmp"; then
  echo '::error::В журнале приложения обнаружено предупреждение или ошибка'
  exit 1
fi
grep -Fq 'Активный режим звука [' "$tmp"
grep -Fq 'Silero Stress model loaded successfully' "$tmp"
echo 'Runtime log OK'
