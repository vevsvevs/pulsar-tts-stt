"""One integration-test entry point for prepared releases and pull requests."""
import os
from pathlib import Path
import shutil
import subprocess
import time

from test_plan import expand

# Tests requiring the installed SDK or Wyoming run in the actual target image.
# Tests already exercised by test-source.sh do not need a third invocation.
UNIT = {
    "gateway": "monitor boot components recognition stt agent",
    "diagnostics": "monitor components alisa edge",
    "voice_session": "boot recognition stt",
    "voice_routing": "boot",
    "tts_stream": "boot",
    "playback": "boot agent",
    "modular_frontend": "frontend",
    "shared_sdk": "frontend lifecycle",
    "retained_children": "lifecycle",
    "cpu_limits": "startup recognition stt",
    "disconnect": "boot recognition stt agent",
    "recognition": "recognition stt",
    "stt_preload": "recognition stt",
    "agent_startup": "agent",
    "integrated_agent": "agent",
    "conversation": "agent",
}
NATIVE = {"frontend", "edge", "lifecycle", "agent", "cpu"}
HOUSE = "sdk/example/offline_assistant/virtual_house"


def run(label, *cmd, **env):
    print(f"::group::{label}", flush=True)
    t = time.monotonic()
    try:
        subprocess.run(cmd, check=True, env={**os.environ, **env})
    finally:
        print("::endgroup::", flush=True)
        print(f"{label} · {time.monotonic()-t:.1f} s", flush=True)


def checks(image, groups, arch):
    def native(name, *args, options=()):
        run(name, "docker", "run", "--rm", "--network", "none", *options,
            "-v", f"{Path.cwd()}/tests:/tests:ro", "--entrypoint", "python",
            image, f"/tests/test_{name}.py", *args)

    if arch == "amd64" and groups & {"monitor", "ui"}:
        run("Mobile and desktop layout", "python3", "tests/test_monitor_layout.py")
    for name, domains in UNIT.items():
        if groups.intersection(domains.split()):
            # agent_startup specifically exercises container PID 1.
            native(name, options=() if name == "agent_startup" else ("--init",))
    if "startup" in groups:
        native("startup_native", options=("--init", "--memory=3g", "--tmpfs", "/data",
                                          "-e", "PULSAR_TEST_DISPOSABLE=1"))
    stt = groups & {"recognition", "stt"}
    if "alisa" in groups:
        run("Alisa and text representations", "bash", "lite/test.sh")
    elif "edge" in groups:
        run("Alisa reference levels", "bash", "lite/test.sh", "levels")
    elif stt and not all(Path(f"samples/lite-{i}.wav").is_file() for i in (0, 1)):
        run("Prepare two offline STT fixtures", "bash", "lite/test.sh", "samples")
    if stt:
        suite = "full" if "stt" in groups else "quick"
        run(f"GigaAM ({suite})", "bash", "scripts/test-stt.sh", image, STT_SUITE=suite,
            STT_EXTRA_TTS=str("lifecycle" in groups).lower())
    elif "lifecycle" in groups:
        native("process_retention_native", "--tts-only", options=("--init", "--cpus=2", "--memory=3g"))
    if "components" in groups:
        run("Disabled components and idle TTS", "bash", "scripts/test-components.sh", image)
    native_groups = groups & NATIVE
    if arch != "amd64":
        native_groups.discard("cpu")
    if native_groups:
        names = ",".join(sorted(native_groups))
        run(f"GigaEdge ({names})", "bash", "scripts/test-gigaedge.sh", image, HOUSE, names)
    if "boot" in groups:
        run("Offline restart (stable)", "bash", "scripts/boot.sh", image)
        run("Offline restart (Supervisor Dev)", "bash", "scripts/boot.sh", "pulsar-dev:check", "dev")


def inventory(image):
    # apt-get upgrade can move even on a cache miss with unchanged pins.
    path = "/usr/share/doc/pulsar-tts-stt/debian-sources.tsv"
    result = subprocess.check_output(["docker", "run", "--rm", "--network", "none",
                                      "--entrypoint", "cat", image, path])
    if not result.strip():
        raise ValueError("Missing package inventory")
    return result


def execute():
    image = os.environ["IMAGE"] + ":" + os.environ["VERSION"]
    mode = os.environ["MODE"]
    arch = os.environ["ARCH"]
    requested = os.environ["SUITES"]
    if requested == "none":
        raise ValueError("No image verification planned")
    actual = requested
    if mode == "full" and requested != "all":
        if inventory(image) != inventory(os.environ["MODEL_IMAGE"]):
            print("::notice::Installed Debian packages changed, running all tests")
            actual = "all"
    groups = expand(set(actual.split(",")))
    print("Selected:", sorted(groups), flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"**{arch}** · Проверки — {', '.join(sorted(groups))}", file=summary)
    checks(image, groups, arch)
    release = Path("release")
    release.mkdir(exist_ok=True)
    if "alisa" in groups:
        with open("tests/phrases.txt", "rb") as phrases, (release / "stress.txt").open("wb") as out:
            subprocess.run(["docker", "run", "--rm", "--network", "none", "-i", "--entrypoint",
                            "python", image, "-c", "import silero_stress, sys\n"
                            "stress = silero_stress.load_accentor()\n"
                            "for line in sys.stdin: print(stress(line.strip()))"],
                           stdin=phrases, stdout=out, check=True)
        for name in ("memory.md", "representations.json"):
            shutil.copyfile(Path("samples") / name, release / name)
    # Write only after successful completion. Stage checks both architectures.
    (release / "suites.txt").write_text(actual + "\n")


if __name__ == "__main__":
    execute()
