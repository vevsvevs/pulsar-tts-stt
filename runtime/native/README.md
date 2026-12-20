# Нативный мост Piper

Сборка рассчитана на Debian bookworm (`amd64`, `arm64`) и CPython 3.12 с
заголовками (например, `python:3.12-slim-bookworm`). В среде сборки нужны:

```sh
apt-get install -y --no-install-recommends build-essential patch libsonic-dev
python -m pip install --only-binary=:all: cmake==3.31.10
```

`libsonic-dev` нужен только при конфигурации: без него CMake eSpeak NG
запрашивает исходники Sonic, даже если его подключение выключено.
Собранный мост не зависит от `libsonic`.

Перед сборкой положите в `build/sources/` следующие архивы:

| Имя | Исходники |
| --- | --- |
| `piper.tar.gz` | [Piper 1.8.0 (`639388b`)](https://codeload.github.com/OHF-Voice/piper1-gpl/tar.gz/639388b6317fc4731e91d53da42aea68fd4166ff) |
| `espeak.tar.gz` | [eSpeak NG (`724808c`)](https://codeload.github.com/espeak-ng/espeak-ng/tar.gz/724808c5a83f9ef95fdd0db886ba7ba537ff224a) |

Из корня репозитория запустите:

```sh
sh runtime/native/build.sh DEST_DIR
```

Скрипт сверяет SHA-256 обоих архивов до распаковки, применяет патч к
Piper и статически включает eSpeak NG в `DEST_DIR/espeakbridge.so`.
Единственный устанавливаемый файл — `espeakbridge.so`: словари не собираются
и не заменяются. Чтобы загрузить мост как `piper.espeakbridge`, удалите
прежний `espeakbridge*.so` из каталога пакета `piper` и скопируйте новый файл
туда. Проверка утечки в среде с установленным мостом и данными eSpeak NG:

```sh
python tests/bridge.py
```

## Лицензия и происхождение

`espeakbridge.patch` переносит [исправление Piper](https://github.com/OHF-Voice/piper1-gpl/commit/e606ab8d1488841be651507fc1717c52021f91df)
на исходники версии 1.8.0. Регрессионный тест адаптирован из того же коммита.
Патч, адаптированный тест и собранный мост распространяются на условиях
GPL-3.0-or-later, а не AGPL-3.0-only. Условия исходных проектов приведены в
[`COPYING` Piper](https://github.com/OHF-Voice/piper1-gpl/blob/639388b6317fc4731e91d53da42aea68fd4166ff/COPYING)
и [`COPYING` eSpeak NG](https://github.com/espeak-ng/espeak-ng/blob/724808c5a83f9ef95fdd0db886ba7ba537ff224a/COPYING).
При распространении моста предоставляйте соответствующие исходники, включая
указанные архивы, патч и файлы сборки.
