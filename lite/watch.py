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

import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"runtime"))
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
        if "LICENSE" in changed:
            raise ValueError("Изменились условия лицензии Pulsar Voices")
        from check_frontend_inputs import validate_dictionary
        eligible=(set(changed)&set(policy["rules"])) - set(policy.get("local_overrides", {}))
        for name in sorted(eligible):
            data=changed[name]
            if name=="voices/alisa/user.txt":validate_dictionary(data)
            else:compile(data,name,"exec")
            Path(name).write_bytes(data)
            before = policy["files"][name]
            policy["files"][name]=sha(data)
            changes.append(f"Pulsar Voices · {name} — {before[:12]} → {sha(data)[:12]}")
        deferred=set(changed)-eligible
        if deferred:
            reports.append("- Другие изменения требуют отдельной сверки: "+", ".join(sorted(deferred)))
        else:
            policy["revision"]=tip
        if eligible:spec.write_text(json.dumps(policy,indent=2)+"\n")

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
    if version == prepare.VERSION:
        changes.append(f"Alisa {version} — {bundle['voice'][:12]} → {digest[:12]}")
    else:
        changes.append(f"Alisa — {prepare.VERSION} → {version}")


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
        from check_frontend_inputs import profile_files, validate_fork
        files = profile_files()
        validate_fork(path,tip)
        prepare.fork_files(work / "new", files, revision=tip, archive_path=path)
        previous = prepare.download(
            "https://codeload.github.com/mitrokun/espeak-ng-data/tar.gz/" + old,
            pins["normalizer"]["sha"],
            work / "old.tar.gz",
        )
        prepare.fork_files(work / "old", files, revision=old, archive_path=previous)
        diff = [
            n
            for n in files.values()
            if prepare.digest(work / "new" / n) != prepare.digest(work / "old" / n)
        ]
        reports.append("- Изменённые файлы нормализации — " + (", ".join(diff) or "нет"))
        if diff:
            notice=Path("THIRD_PARTY_NOTICES")
            notice.write_text(notice.read_text().replace(old,tip))
            pins["normalizer"] = {"rev": tip, "sha": prepare.digest(path)}
            changes.append(f"Mitrokun (RUAccent) — {old[:12]} → {tip[:12]}")


# The old fixed five-package scanner has been replaced by the central inventory.
# Source pins are changed only in a candidate checkout, never in the app.
from update_scan import changelog, debian_changes, scan

generations = []
scope = os.getenv("UPDATE_SCOPE", "all")
if os.getenv("SCAN_UPSTREAM", "true") == "true":
    for task in (check_voice, check_normalizer) if scope in ("all","voice") else ():
        try:
            task()
        except Exception as exc:
            errors.append(task.__name__)
            print(type(exc).__name__, exc)
    try:
        generations = scan(pins, reports, changes, scope)
    except Exception as exc:
        errors.append("dependency registry")
        print(type(exc).__name__, exc)
else:
    reports.append("- Использованы закреплённые версии из выбранной ветки.")
try:
    from check_frontend_inputs import catalog_report
    reports.append("- "+catalog_report(pins))
except Exception as exc:
    errors.append("frontend input contract")
    print(type(exc).__name__,exc)
# Native inventory from both CPU runners. A change invalidates apt layers,
# even if the Python base image or model pins are unchanged.
inventory = Path("inventory")
apt_path = Path("lite/debian-packages.json")
# Package changes trigger a build and appear only in the workflow report.
debian = []
if os.getenv("SCAN_UPSTREAM", "true") == "true" and inventory.exists() and scope in ("all","base"):
    base = json.loads(Path("lite/update_sources.json").read_text())["python_base"]
    for arch in ("amd64", "arm64"):
        if (inventory / arch / "base.txt").read_text().strip() != base["tag"]+"@"+base["digest"]:
            raise ValueError(f"{arch}: Python base changed during apt inventory, retry the scan")
    new = {arch: json.loads((inventory / arch / "packages.json").read_text())
           for arch in ("amd64", "arm64")}
    previous = json.loads(apt_path.read_text()) if apt_path.exists() else {}
    debian = debian_changes(previous, new)
    if debian:
        apt_path.write_text(json.dumps(new, sort_keys=True, indent=2)+"\n")
    reports.append("- Debian: проверены кандидаты apt на AMD64 и ARM64")
Path("export-plan.json").write_text(json.dumps(generations)+"\n")

cfg = Path("config.yaml")
pending = Path("pulsar/next.md")
draft = pending.read_text().strip() if pending.is_file() else ""
changed = bool(changes or debian or draft) or os.getenv("FORCE_PATCH") == "true"
if changed:
    pending.unlink(missing_ok=True)
    if bundle["normalizer"] != pins["normalizer"] or any(x.startswith("Alisa ") for x in changes):
        pins["previous"] = bundle
    root.write_text(json.dumps(pins, indent=2) + "\n")
    log = Path("CHANGELOG.md")
    if changes or debian or draft:
        reports.append("\n### Изменения в сборке\n")
        if draft:
            reports.append(draft)
        reports.extend("- " + item for item in changes + debian)
    version = re.search(r'^version: "([0-9.]+)"', cfg.read_text(), re.MULTILINE)[1]
    nums = version.split(".")
    new = os.getenv("TARGET_VERSION") or ".".join(nums[:2] + [str(1 + int(nums[2] if len(nums) > 2 else 0))])
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+",new):
        raise ValueError("Invalid target version")
    cfg.write_text(cfg.read_text().replace(f'version: "{version}"', f'version: "{new}"'))
    log.write_text(changelog(log.read_text(), new, changes,
                             stable=os.getenv("PREVIOUS_VERSION"), pending=draft))
    readme = Path("pulsar/repository.md")
    readme.write_text(re.sub(r"(ghcr.io/vevsvevs/pulsar-tts-stt:)[0-9]+[.][0-9]+[.][0-9]+",
                             lambda match: match[1] + new, readme.read_text()))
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
        "changed=" + str(changed).lower(),
        file=out,
    )
    print("export=" + json.dumps(generations,separators=(",",":")), file=out)
    print("errors=" + str(bool(errors)).lower(), file=out)
