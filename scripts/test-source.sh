#!/bin/bash
set -euo pipefail
bash tests/release-state.sh
bash tests/dev-promotion.sh
bash tests/build-mode.sh
bash tests/stage.sh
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
if [[ -f tests/test_monitor_ui.js ]]; then node tests/test_monitor_ui.js; fi
PYTHONPATH=runtime python3 tests/test_experiment_frontend.py
PYTHONPATH=tools python3 tests/test_gigaam_quality.py
PYTHONPATH=tools:lite:runtime python3 -m unittest discover -s tests -p test_updates.py
