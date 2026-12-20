"""Build a reviewable update patch. No network checks in the HAOS service."""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

import prepare

root = Path("lite/sources.json")
pins = json.loads(root.read_text())
bundle = {
    "version": prepare.VERSION,
    "voice": prepare.expected_hash(),
    "normalizer": pins["normalizer"].copy(),
}
reports = []
changes = []
errors = []


def get(url):
    with urllib.request.urlopen(url, timeout=60) as stream:
        return json.load(stream)


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", "repos/" + path], timeout=90))


def note(title, old, new):
    result = "без изменений" if old == new else f"{old} → {new}"
    reports.append(f"- {title} — {result}")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def check_voice():
    spec = Path("lite/upstream.json")
    policy = json.loads(spec.read_text())
    repo = policy["repository"]
    tip = api(repo + "/commits/HEAD")["sha"]
    note("Исходный Pulsar Voices", policy["revision"], tip)
    if not re.fullmatch("[a-f0-9]{40}", tip):
        raise ValueError("Invalid source revision")
    changed = {}
    for name, old in policy["files"].items():
        if prepare.digest(Path(name)) != policy.get("local_overrides", {}).get(name, old):
            raise ValueError(f"Local changes to {name}, review before updating")
        if tip == policy["revision"]:
            continue
        data = base64.b64decode(api(repo + "/contents/" + name + "?ref=" + tip)["content"])
        if sha(data) != old:
            changed[name] = data
    if changed:
        reports.append("- Изменения Pulsar Voices — " + ", ".join(changed))
        if set(changed) <= set(policy["rules"]):
            for name, data in changed.items():
                compile(data, name, "exec")
                Path(name).write_bytes(data)
                policy["files"][name] = sha(data)
                changes.append(name)
            policy["revision"] = tip
            spec.write_text(json.dumps(policy, indent=2) + "\n")
        else:
            reports.append(
                "- Изменения запуска, словаря, лицензии или нативного кода требуют отдельной сверки."
            )
            if "LICENSE" in changed:
                return

    def read(name):
        return base64.b64decode(
            api(repo + "/contents/voices/alisa/" + name + "?ref=" + tip)["content"]
        )

    manifest = read("manifest.json")
    model = json.loads(manifest)
    version = model["version"]
    sums = read("SHA256SUMS")
    digest, name = sums.decode().split()
    note("Alisa", prepare.VERSION, version)
    if digest == bundle["voice"] and version == prepare.VERSION:
        return
    if (
        not re.fullmatch("[a-f0-9]{64}", digest)
        or not re.fullmatch(r"alisa-v[0-9][a-zA-Z0-9.-]*", version)
        or name != f"pulsar-{version}.tar.gz"
    ):
        raise ValueError("Новый формат архива")
    for field in ("license", "base", "engine", "language", "sample_rate", "id", "num_speakers"):
        if model.get(field) != prepare.MODEL[field]:
            reports.append(f"- Alisa требует проверки совместимости или лицензии ({field})")
            return
    if model["license"] != "AGPL-3.0-only" or set(model["files"]) != set(prepare.MODEL["files"]):
        raise ValueError("Нужна проверка состава Alisa")
    notice = read("NOTICE")
    if (
        sha(notice) != model["files"]["NOTICE"]["sha256"]
        or notice != Path("voices/alisa/NOTICE").read_bytes()
    ):
        reports.append("- Изменились условия или сведения NOTICE. Нужна проверка.")
        return
    with tempfile.TemporaryDirectory() as work:
        archive = prepare.download(
            f"https://github.com/{repo}/releases/download/{version}/{name}",
            digest,
            Path(work) / name,
        )
        prepare.unpack(archive, digest, Path(work) / "voice", manifest)
    Path("voices/alisa/manifest.json").write_bytes(manifest)
    Path("voices/alisa/SHA256SUMS").write_bytes(sums)
    changes.append("Alisa " + version)


def check_normalizer():
    old = pins["normalizer"]["rev"]
    tip = api("mitrokun/espeak-ng-data/commits/HEAD")["sha"]
    note("mitrokun", old, tip)
    if tip == old:
        return
    if not re.fullmatch("[0-9a-f]{40}", tip):
        raise ValueError("Invalid revision")
    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        path = work / "new.tar.gz"
        with (
            urllib.request.urlopen(
                "https://codeload.github.com/mitrokun/espeak-ng-data/tar.gz/" + tip, timeout=150
            ) as response,
            path.open("wb") as target,
        ):
            shutil.copyfileobj(response, target)
        files = {f"wyoming_piper_accent/2.0+/{n}": n for n in prepare.FORK}
        prepare.fork_files(work / "new", files, revision=tip, archive_path=path)
        previous = prepare.download(
            "https://codeload.github.com/mitrokun/espeak-ng-data/tar.gz/" + old,
            pins["normalizer"]["sha"],
            work / "old.tar.gz",
        )
        prepare.fork_files(work / "old", files, revision=old, archive_path=previous)
        diff = [
            n
            for n in prepare.FORK
            if prepare.digest(work / "new" / n) != prepare.digest(work / "old" / n)
        ]
        reports.append("- Изменённые файлы нормализации — " + (", ".join(diff) or "нет"))
        if diff:
            pins["normalizer"] = {"rev": tip, "sha": prepare.digest(path)}
            changes.append("mitrokun " + tip[:12])


def check_flash():
    data = get("https://huggingface.co/api/models/YatharthS/FlashSR?blobs=true")
    tip = data["sha"]
    note("FlashSR", pins["flashsr"]["revision"], tip)
    if tip == pins["flashsr"]["revision"]:
        return
    if data["cardData"]["license"] != "apache-2.0":
        raise ValueError("Проверить лицензию FlashSR")
    digest = next(
        x["lfs"]["sha256"] for x in data["siblings"] if x["rfilename"] == "onnx/model.onnx"
    )
    if not re.fullmatch("[0-9a-f]{64}", digest) or not re.fullmatch("[0-9a-f]{40}", tip):
        raise ValueError("Invalid FlashSR metadata")
    if digest != pins["flashsr"]["sha"]:
        pins["flashsr"] = {"revision": tip, "sha": digest}
        changes.append("FlashSR " + tip[:12])


def piper_sources(version):
    repo = "OHF-Voice/piper1-gpl"
    rev = api(f"{repo}/commits/v{version}")["sha"]
    if not re.fullmatch("[a-f0-9]{40}", rev):
        raise ValueError("Invalid Piper revision")
    source = base64.b64decode(api(repo + "/contents/CMakeLists.txt?ref=" + rev)["content"])
    espeak = prepare.SOURCES["espeak"][0].split("/")[-1]
    if not re.search(rb"GIT_TAG\s+" + espeak.encode() + rb"\b", source):
        reports.append("- Изменена ревизия eSpeak NG. Требуется сверка исходников.")
        return False
    with urllib.request.urlopen(
        "https://codeload.github.com/" + repo + "/tar.gz/" + rev, timeout=120
    ) as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    pins["piper"] = {"rev": rev, "sha": digest}
    return True


def package(name):
    for file in ("common.lock", "runtime-amd64.lock"):
        lock = Path("requirements") / file
        line = next((x for x in lock.read_text().splitlines() if x.startswith(name + "==")), None)
        if line:
            break
    old = line.split()[0].split("==")[1]
    info = get(f"https://pypi.org/pypi/{name}/json")
    meta = info["info"]
    new = meta["version"]
    note(name, old, new)
    if new == old:
        return
    if not re.fullmatch(r"\d+(\.\d+){1,2}", new) or tuple(map(int, new.split("."))) <= tuple(
        map(int, old.split("."))
    ):
        reports.append(f"- {name} пропущен. Проверить номер выпуска.")
        return
    group = {
        "piper-tts": "P",
        "wyoming-piper": "P",
        "wyoming": "W",
        "silero-stress": "S",
        "onnxruntime": "O",
    }[name]
    if group not in selected:
        reports.append(f"- {name} отложен для раздельной проверки.")
        return
    license_name = (meta.get("license_expression") or meta.get("license") or "").strip().lower()
    allowed = {"gpl-3.0-or-later"} if name == "piper-tts" else {"mit", "mit license"}
    if license_name not in allowed and not (
        name == "silero-stress"
        and not license_name
        and "License :: OSI Approved :: MIT License" in meta["classifiers"]
    ):
        reports.append(f"- {name} требует сверки лицензии.")
        return

    def compatible(filename, cpu):
        if name == "piper-tts":
            return bool(
                re.search(r"-cp3(?:9|10|11|12)-abi3-manylinux.*" + cpu + r"\.whl$", filename)
            )
        if name == "onnxruntime":
            return "-cp312-cp312-manylinux" in filename and filename.endswith(cpu + ".whl")
        return filename.endswith("-py3-none-any.whl")

    targets = [(lock, "x86_64")]
    if lock.name == "runtime-amd64.lock":
        targets.append((lock.with_name("runtime-arm64.lock"), "aarch64"))
    edits = {}
    for path, cpu in targets:
        wheels = [x for x in info["urls"] if not x["yanked"] and compatible(x["filename"], cpu)]
        if len(wheels) != 1:
            reports.append(f"- {name} требует выбора совместимого wheel ({cpu}).")
            return
        digest = wheels[0]["digests"]["sha256"]
        if not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Invalid package digest")
        content = path.read_text()
        (current,) = (x for x in content.splitlines() if x.startswith(f"{name}=={old} "))
        edits[path] = content.replace(current, f"{name}=={new} --hash=sha256:{digest}")
    if name == "piper-tts" and not piper_sources(new):
        return
    for path, content in edits.items():
        path.write_text(content)
    changes.append(name + " " + new)
    groups.add(group)
    notice = Path("THIRD_PARTY_NOTICES")
    title = {
        "wyoming-piper": "Wyoming Piper",
        "wyoming": "Wyoming",
        "piper-tts": "Piper TTS",
        "silero-stress": "Silero Stress",
    }.get(name)
    if title:
        text = notice.read_text().replace(f"{title} {old}", f"{title} {new}")
        if name == "piper-tts":
            text = re.sub(
                r"piper1-gpl/tree/[a-f0-9]{40}", "piper1-gpl/tree/" + pins["piper"]["rev"], text
            )
        notice.write_text(text)


# P = Piper + Wyoming Piper (coupled by pip), W = protocol, S = stress,
# O = runtime, D = voice, normalization and audio models.
plans = os.getenv("RETRY_PLANS", "").split(",") if os.getenv("RETRY_PLANS") else []
if len(plans) > 10 or any(not re.fullmatch("[DPWSO]{1,4}", item) for item in plans):
    raise ValueError("Unknown group")
selected = plans.pop(0) if plans else "DPWSO"
groups = set()
if selected != "DPWSO":
    reports.append(f"- Повторная сборка группы {selected}. См. предыдущую попытку в Actions.")
for task in [
    check_voice,
    check_normalizer,
    check_flash,
    "silero-stress",
    "piper-tts",
    "onnxruntime",
    "wyoming",
    "wyoming-piper",
]:
    try:
        if isinstance(task, str):
            package(task)
        elif "D" in selected:
            n = len(changes)
            task()
            if len(changes) > n:
                groups.add("D")
    except Exception as exc:  # noqa: BLE001 - record failure and check remaining sources
        errors.append(str(task if isinstance(task, str) else task.__name__))
        print(type(exc).__name__, exc)

cfg = Path("pulsar/config.yaml")
pending = Path("pulsar/next.md")
if pending.is_file():
    changes.append(pending.read_text().strip())
    pending.unlink()
if changes or os.getenv("FORCE_PATCH") == "true":
    if bundle["normalizer"] != pins["normalizer"] or any(x.startswith("Alisa ") for x in changes):
        pins["previous"] = bundle
    root.write_text(json.dumps(pins, indent=2) + "\n")
    log = Path("pulsar/CHANGELOG.md")
    description = ", ".join(changes) or "Изменения приложения"
    version = re.search(r'^version: "([0-9.]+)"', cfg.read_text(), re.MULTILINE)[1]
    nums = version.split(".")
    new = ".".join(nums[:2] + [str(1 + int(nums[2] if len(nums) > 2 else 0))])
    cfg.write_text(cfg.read_text().replace(f'version: "{version}"', f'version: "{new}"'))
    log.write_text(f"## {new}\n\n{description}\n\n" + log.read_text())
    reports.append(
        f"- Подготовлен кандидат {new}. Перед выпуском проверьте журнал тестов, изменения и уведомления о лицензиях."
    )
else:
    reports.append("- Автоматических замен нет.")
if errors:
    reports.append("- Не удалось проверить — " + ", ".join(errors))
summary = "## Проверка обновлений Pulsar TTS/STT\n\n" + "\n".join(reports) + "\n"
Path("report.md").write_text(summary)
print(summary)
with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
    out.write(summary)
with open(os.environ["GITHUB_OUTPUT"], "a") as out:
    print(
        "changed=" + str(bool(changes) or os.getenv("FORCE_PATCH") == "true").lower(),
        file=out,
    )
    if selected == "DPWSO" and len(groups) > 1:
        ordered = "".join(group for group in "PSOWD" if group in groups)
        plans = list(dict.fromkeys([ordered.replace(g, "") for g in ordered] + list(ordered)))
    print("plans=" + ",".join(plans), file=out)
    print("errors=" + str(bool(errors)).lower(), file=out)
