"""Plan integration tests from the last successful activation to the *prepared* tree."""
import re
import subprocess
import sys

import changes
import update_groups

GROUPS = set("ui monitor alisa edge frontend boot lifecycle startup components recognition stt agent cpu".split())
# Shared process boundaries affect all services, without changing speech models.
SHARED = {"startup", "lifecycle", "recognition", "agent", "components"}
RULES = {}


def register(groups, paths):
    for path in paths.split():
        assert path not in RULES, path
        RULES[path] = set(groups.split())


register("ui", "runtime/settings.html runtime/monitor.html scripts/test-pages.sh "
               "tests/test_web_ui.js tests/test_monitor_ui.js tests/test_monitor_layout.py")
register("monitor", "runtime/monitor.py runtime/memory.py tests/test_monitor_http.py tests/test_memory.py")
register("ui components recognition agent", "runtime/web_settings.py")
register("agent", """
runtime/agent_startup.py runtime/conversation.py
runtime/conversation_worker.py runtime/gigaedge_conversation.py
runtime/scene_store.py runtime/gigaedge_core.yaml tests/agent_startup_native.py
tests/gigaedge_conversation_wyoming.py tests/test_agent_startup.py tests/test_conversation.py
tests/test_integrated_agent.py tests/test_ha_assist.py tests/test_session_cache.py
""")
register("agent cpu", "tests/virtual_ha.py")
register("agent recognition boot", "runtime/assist_session.py runtime/ha_assist.py")
register("alisa", "runtime/run.py runtime/experiment_frontend.py")
register("cpu", "scripts/test-agent-cpu.sh tests/agent_cpu.py")
register("recognition", """
runtime/recognition.py runtime/replacements.py tests/test_recognition.py
tests/test_stt_preload.py tests/test_gigaam_quality.py tests/stt_disconnect_native.py
""")
register("stt", "scripts/test-stt.sh tests/stt.py tests/cache_stt.py")
register("alisa", "tests/bridge.py lite/series.py lite/test.sh lite/install_voice.py")
register("edge", "runtime/gigaedge_tts.py tests/gigaedge_wyoming.py tests/inspect_gigaedge.py "
                 "tests/check_voice_levels.py lite/bake_edge.py")
register("edge agent", "tests/test_gigaedge.py")
register("frontend", """
runtime/frontend_pipeline.py runtime/frontend_contract.py runtime/mitrokun_profiles.py
runtime/pulsar_text.py runtime/ruaccent_models.py lite/bake_text.py lite/backend.py
lite/export.py lite/compare.py tests/test_modular_frontend.py tests/test_mitrokun_profiles.py
tests/representations.py scripts/test-shared-frontend.sh tests/phrases.txt
""")
register("frontend lifecycle", "runtime/shared_speech.py tests/test_shared_sdk.py")
register("frontend lifecycle agent cpu", "runtime/gigaedge_models.py runtime/gigaedge_native.py")
register("agent cpu", "lite/bake_conversation.py")
register("alisa edge", "lite/resampler.py lite/output_mode.py tests/smoke.py evaluation/wyoming_tts.py")
register("boot", "scripts/boot.sh tests/test_tts_stream.py tests/test_voice_routing.py")
register("boot recognition", "runtime/ha_discovery.py tests/test_voice_session.py tests/test_preload_lookup.py")
register("boot agent", "runtime/playback.py tests/test_playback.py")
register("lifecycle", """
runtime/graph_cache.py tests/test_graph_cache.py tests/test_graph_cache_native.py
tests/voice_switch.py tests/test_retained_children.py
""")
register("startup", "tests/test_startup_native.py")
register("components", "scripts/test-components.sh tests/test_diagnostics.py")
register("lifecycle recognition", "tests/test_process_retention_native.py")
register("lifecycle recognition agent", "runtime/worker_memory.py tests/test_disconnect.py")
register("boot recognition agent", "runtime/diagnostics.py scripts/check-logs.sh tests/test_runtime_logs.py")
register("frontend lifecycle edge agent cpu", "scripts/test-gigaedge.sh")
register(" ".join(SHARED | {"frontend"}), "runtime/component_worker.py")
register(" ".join(SHARED), """
runtime/gateway.py runtime/worker.py runtime/live.py
runtime/model_store.py runtime/model_ready.py lite/boot.py
runtime/settings.py runtime/cpu_limits.py lite/cpu_threads.py tests/test_gateway.py
tests/test_worker.py tests/test_cpu_limits.py tests/test_shared_settings.py
""")
# These checks always run once on the host. A change to the dispatcher itself
# is intentionally unknown, so that the complete dispatcher is exercised.
register("", """
tests/test_bundled_conversation.py tests/test_archive.py tests/test_updates.py
tests/test_update_groups.py tests/test_suites.py tests/test_experiment_frontend.py
tests/stage.sh tests/build-mode.sh tests/dev-promotion.sh tests/release-state.sh
scripts/test-source.sh .github/workflows/check.yml tests/overlays.sh
""")


def expand(groups):
    if "all" in groups:
        return GROUPS - {"recognition"}
    result = set(groups)
    if result - GROUPS:
        raise ValueError(f"Unknown test group: {result - GROUPS}")
    if "frontend" in result:
        result.update(("alisa", "edge"))
    if result & {"alisa", "edge", "lifecycle"}:
        result.add("boot")
    if "stt" in result:
        result.discard("recognition")
    return result


def selection(path, old, new):
    extra = update_groups.classify(path, old, new)
    if extra is not None:
        return extra
    if path in changes.DOCS or re.fullmatch(r"docs/[\w.-]+\.md", path):
        return set()
    return RULES.get(path, {"all"})


def plan(start, end):
    def git(*args):
        return subprocess.check_output(["git", *args])

    delta = git("diff", "--raw", "--no-renames", "-z", start, end, "--").split(b"\0")
    assert delta.pop() == b""
    groups = set()
    for raw, path in zip(delta[::2], delta[1::2], strict=True):
        before, after, *_ = raw.decode("ascii").removeprefix(":").split()
        if after == "000000" and before == "100644" and path.decode() in changes.DOCS:
            continue  # prepare.sh consumes pulsar/next.md
        if after not in {"100644", "100755"} or before not in {after, "000000"}:
            return "all"
        name = path.decode()
        old = None if before == "000000" else git("show", start + ":" + name)
        new = git("show", end + ":" + name)
        selected = selection(name, old, new)
        print(f"{name!r} -> {','.join(sorted(selected)) or 'source'}", file=sys.stderr)
        if "all" in selected:
            return "all"
        groups.update(selected)
    return ",".join(sorted(expand(groups))) or "none"


if __name__ == "__main__":
    print(plan(*sys.argv[1:]))
