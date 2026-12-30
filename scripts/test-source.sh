#!/bin/bash
set -euo pipefail
bash tests/release-state.sh
bash tests/dev-promotion.sh
bash tests/build-mode.sh
bash tests/stage.sh
PYTHONPATH=scripts python3 tests/test_update_groups.py
PYTHONPATH=scripts python3 tests/test_suites.py
PYTHONPATH=runtime:lite python3 tests/test_bundled_conversation.py
PYTHONPATH=runtime python3 tests/cache_stt.py
python3 -m unittest discover -s tests -p test_archive.py
PYTHONPATH=runtime python3 tests/test_worker.py
PYTHONPATH=runtime python3 tests/test_session_cache.py
PYTHONPATH=runtime python3 tests/test_graph_cache.py
PYTHONPATH=runtime python3 tests/test_ha_assist.py
PYTHONPATH=runtime python3 tests/test_preload_lookup.py
PYTHONPATH=runtime python3 tests/test_shared_settings.py
PYTHONPATH=runtime python3 tests/test_memory.py
PYTHONPATH=runtime python3 tests/test_monitor_http.py
python3 tests/test_runtime_logs.py
node tests/test_web_ui.js
PYTHONPATH=runtime python3 tests/test_experiment_frontend.py
PYTHONPATH=tools python3 tests/test_gigaam_quality.py
if [[ ${1:-} != --after-scan ]]; then
  PYTHONPATH=tools:lite:runtime python3 -m unittest discover -s tests -p test_updates.py
fi
