"""Smallest safe build for a complete, already prepared Dev commit."""
import re
import subprocess
import sys

DOCS = {"CHANGELOG.md", "DOCS.md", "README.md", "pulsar/README.md",
        "pulsar/repository.md", "pulsar/next.md"}
PAGES = {"runtime/monitor.html", "runtime/settings.html"}
UI_TESTS = {"tests/test_monitor_ui.js", "tests/test_web_ui.js", "tests/test_monitor_http.py"}
# Host-side checks and their selector never enter the Docker build context.
# "docs" means reuse the exact image. test_plan determines whether that image
# also needs to run checks before a new activation is allowed.
CHECKS = {
    ".github/workflows/check.yml", ".github/workflows/compile.yml",
    "scripts/stage.sh", "scripts/select.sh", "scripts/build-mode.sh", "scripts/check-logs.sh",
    "scripts/test_plan.py", "scripts/update_groups.py", "scripts/run_suites.py",
    "tests/stage.sh", "tests/dev-promotion.sh", "tests/release-state.sh",
    "scripts/changes.py", "scripts/boot.sh", "lite/test.sh",
    "scripts/test-agent-cpu.sh", "scripts/test-components.sh",
    "scripts/test-experiment-frontend.sh", "scripts/test-gigaedge.sh",
    "scripts/test-pages.sh", "scripts/test-shared-frontend.sh",
    "scripts/test-source.sh", "scripts/test-stt.sh",
    "tests/build-mode.sh", "tests/overlays.sh", "tests/voice_switch.py",
    "tests/gigaedge_conversation_wyoming.py",
}
# These modules are also inputs to the baked model layers.
BAKED = {"runtime/frontend_contract.py", "runtime/gigaedge_models.py",
         "runtime/ruaccent_models.py"}
LEVELS = ("docs", "ui", "runtime", "full")


def level(path, old, new):
    # Reject symlinks, submodules, permissions changes and unknown file types.
    if path in CHECKS and old in {new, "000000"} and new in {"100644", "100755"}:
        return "docs"
    if {old, new} - {"100644", "000000"}:
        return "full"
    if path in DOCS or re.fullmatch(r"docs/[\w.-]+\.md", path):
        return "docs"
    if (path in UI_TESTS or re.fullmatch(r"tests/\w+\.py", path)) and new == "100644":
        return "docs"
    if path in PAGES and new == "100644":
        return "ui"
    if path in BAKED:
        return "full"
    if re.fullmatch(r"runtime/[a-zA-Z_]\w*\.py", path):
        return "runtime"
    if path in {"lite/boot.py", "lite/cpu_threads.py", "lite/resampler.py",
                "lite/output_mode.py"} and new == "100644":
        return "runtime"
    return "full"


def classify(start, end):
    # Compare trees, not the latest commit or a user-supplied list of changes.
    delta = subprocess.check_output([
        "git", "diff", "--raw", "--no-renames", "-z", start, end, "--",
        ".", ":(exclude)dev.json", ":(exclude)Dockerfile"])
    fields = delta.split(b"\0")
    assert fields.pop() == b"" and len(fields) % 2 == 0
    levels = ["docs"]
    for raw, path in zip(fields[::2], fields[1::2], strict=True):
        old, new, *_ = raw.decode("ascii").removeprefix(":").split()
        levels.append(level(path.decode(), old, new))
    return max(levels, key=LEVELS.index)


if __name__ == "__main__":
    print(classify(*sys.argv[1:]))
