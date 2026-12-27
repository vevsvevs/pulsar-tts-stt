"""Registry-driven probes. Download immutable data, never import upstream code.

An update is a *candidate*; only native CI can publish it. Python wheels must
support CPython 3.12 and Debian Bookworm on both supported CPUs.
"""
from __future__ import annotations

import ast
import hashlib
import html.parser
import json
import re
import subprocess
import urllib.request
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import parse_wheel_filename
from packaging.version import Version, InvalidVersion

REGISTRY = Path("lite/update_sources.json")
LOCKS = [Path(p) for p in ("requirements/common.lock", "requirements/runtime-amd64.lock",
                         "requirements/runtime-arm64.lock", "requirements/build.lock", "lite/convert.lock")]
CPUS = ("x86_64", "aarch64")
SHA = re.compile(r"[0-9a-f]{64}\Z")
REV = re.compile(r"[0-9a-f]{40}\Z")
# A physical continuation is part of the preceding requirement, not a new pin.
REQ = re.compile(r"(?m)^([A-Za-z0-9._-]+)==([^\s]+)[ \t]+(?:[^\n]*\\\n[ \t]*)*[^\n]*")
PYTHON = "3.12"


def get(url):
    with urllib.request.urlopen(url, timeout=60) as f:
        return json.load(f)


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", "repos/" + path], timeout=90))


def revision(repo):
    rev = api(repo + "/commits/HEAD")["sha"]
    if not REV.fullmatch(rev):
        raise ValueError(f"{repo}: invalid revision")
    return rev


def digest_url(url, *, maximum=3_000_000_000):
    h = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(url, timeout=120) as f:
        if not f.url.startswith("https://"):
            raise ValueError("HTTPS required")
        while chunk := f.read(1024 * 1024):
            size += len(chunk)
            if size > maximum:
                raise ValueError("Unexpected resource size")
            h.update(chunk)
    return h.hexdigest(), size


def tags_for(cpu):
    platforms = [f"manylinux_2_{n}_{cpu}" for n in range(36, 16, -1)]
    platforms.append(f"manylinux2014_{cpu}")
    if cpu == "x86_64":
        platforms.extend(("manylinux2010_x86_64", "manylinux1_x86_64"))
    platforms.append(f"linux_{cpu}")
    return list(cpython_tags((3, 12), platforms=platforms)) + list(compatible_tags((3, 12), interpreter="cp312", platforms=platforms))


TAGS = {cpu: {tag: i for i, tag in enumerate(tags_for(cpu))} for cpu in CPUS}


def file_score(item, cpu, sdist=False):
    if item.get("yanked") or not SHA.fullmatch(item.get("digests", {}).get("sha256", "")):
        return None
    if item.get("requires_python") and not SpecifierSet(item["requires_python"]).contains(PYTHON):
        return None
    if sdist:
        return 0 if item["packagetype"] == "sdist" else None
    if item["packagetype"] != "bdist_wheel":
        return None
    try:
        _, _, _, tags = parse_wheel_filename(item["filename"])
    except ValueError:
        return None
    scores = [TAGS[cpu][tag] for tag in tags if tag in TAGS[cpu]]
    return min(scores) if scores else None


def version_candidates(info, old, cpus=CPUS, sdist=False):
    """Yield only versions with a compatible file for *every* target."""
    versions = []
    for version, items in info.get("releases", {}).items():
        try:
            v = Version(version)
        except InvalidVersion:
            continue
        if not v.is_prerelease and not v.is_devrelease and v > Version(old):
            versions.append((v, version, items))
    for _, ver, items in sorted(versions, reverse=True):
        selected = {}
        for cpu in cpus:
            ranked = [(score, f["filename"], f) for f in items if (score := file_score(f, cpu, sdist)) is not None]
            if not ranked:
                break
            selected[cpu] = min(ranked, key=lambda x: (x[0], x[1]))[2]
        if len(selected) == len(cpus):
            yield ver, selected


def pypi(name, cache):
    if name not in cache:
        cache[name] = get(f"https://pypi.org/pypi/{name}/json")
    return cache[name]


def source_archive(repo, rev):
    if not REV.fullmatch(rev):
        raise ValueError("Invalid source revision")
    return {"rev": rev, "sha": digest_url(f"https://codeload.github.com/{repo}/tar.gz/{rev}")[0]}


def piper_sources(version, pins):
    import base64
    repo = "OHF-Voice/piper1-gpl"
    rev = api(f"{repo}/commits/v{version}")["sha"]
    data = base64.b64decode(api(repo + "/contents/CMakeLists.txt?ref=" + rev)["content"]).decode()
    match = re.search(r"GIT_REPOSITORY\s+https://github\.com/espeak-ng/espeak-ng(?:\.git)?\s+GIT_TAG\s+([0-9a-f]{40})", data)
    if not match:
        raise ValueError("Piper eSpeak pin not recognized")
    espeak = match.group(1)
    new = source_archive(repo, rev)
    other = pins.get("espeak")
    if not other or other["rev"] != espeak:
        other = source_archive("espeak-ng/espeak-ng", espeak)
    pins.update(piper=new, espeak=other)


def lock_pins():
    result = {}
    for path in LOCKS:
        for m in REQ.finditer(path.read_text()):
            name, version = m.groups()
            result.setdefault(name, []).append((path, version, m.group(0)))
    return result


def update_locks(pins, registry, reports, changes, cache):
    locked=lock_pins()
    for name, entries in locked.items():
        old = max((v for _, v, _ in entries), key=Version)
        info = pypi(name, cache)
        candidates = version_candidates(info, old, sdist=name in {"docopt", "eng-to-ipa"})
        if name == "mpmath" and "sympy" in locked:
            required = dependency_range("sympy", locked["sympy"][0][1], name, cache)
            candidates = (c for c in candidates if c[0] in required)
        candidate = next(candidates, None)
        reports.append(f"- PyPI {name}: {old} → {info['info']['version']}" +
                       (" (совместимые файлы AMD64/ARM64)" if candidate else " (нет более новой совместимой версии)"))
        if not candidate:
            continue
        ver, files = candidate
        if name == "piper-tts":
            piper_sources(ver, pins)
        if name == "num2words":
            source = next((f for f in info["releases"][ver] if f["packagetype"]=="sdist" and
                           not f.get("yanked") and SHA.fullmatch(f["digests"]["sha256"])), None)
            if source is None or not source["url"].startswith("https://files.pythonhosted.org/"):
                reports.append("- num2words: отсутствие соответствующего исходного архива")
                continue
            pins["num2words"] = {"url":source["url"], "sha":source["digests"]["sha256"]}
        for path, _, line in entries:
            cpu = "x86_64" if path.name == "runtime-amd64.lock" else "aarch64" if path.name == "runtime-arm64.lock" else None
            digests = sorted({f["digests"]["sha256"] for key,f in files.items() if cpu in (None,key)})
            new = f"{name}=={ver} " + " ".join("--hash=sha256:"+h for h in digests)
            content = path.read_text()
            if line not in content:
                raise ValueError(f"Pin changed concurrently: {name}")
            path.write_text(content.replace(line,new,1))
        changes.append(f"{name} {ver}")
        if name in registry["export_packages"] and any(p != LOCKS[-1] for p,_,_ in entries):
            registry["export_packages"][name] = ver
        if name == "cmake":
            registry["native_cmake"] = ver
        notice = Path("THIRD_PARTY_NOTICES")
        title = {"ruaccent":"RUAccent","razdel":"Razdel","piper-tts":"Piper TTS","wyoming":"Wyoming","wyoming-piper":"Wyoming Piper","silero-stress":"Silero Stress","onnx-asr":"onnx-asr"}.get(name)
        if title:
            text = notice.read_text().replace(f"{title} {old}", f"{title} {ver}")
            if name == "piper-tts":
                text = re.sub(r"piper1-gpl/tree/[a-f0-9]{40}", "piper1-gpl/tree/"+pins["piper"]["rev"],text)
            notice.write_text(text)


class Links(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs = []
    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.refs.append(href)


def cpu_wheels(package):
    url = f"https://download.pytorch.org/whl/cpu/{package}/"
    parser = Links()
    with urllib.request.urlopen(url, timeout=60) as f:
        parser.feed(f.read().decode())
    versions = {}
    for href in parser.refs:
        parsed = urlsplit(urljoin(url,href))
        name = unquote(parsed.path.rsplit("/",1)[-1])
        try:
            dist, version, _, tags = parse_wheel_filename(name)
        except ValueError:
            continue
        match = re.fullmatch(r"sha256=([0-9a-f]{64})",parsed.fragment)
        if dist != package or version.is_prerelease or version.local not in (None,"cpu") or not match:
            continue
        if parsed.scheme != "https" or parsed.hostname not in ("download.pytorch.org","download-r2.pytorch.org"):
            continue
        for cpu in CPUS:
            if any(tag in TAGS[cpu] for tag in tags):
                versions.setdefault(version,{})[cpu] = (parsed._replace(fragment="").geturl(),match.group(1))
    return versions


def audio_requirement(wheel):
    """Read the selected CPU wheel metadata without importing or installing it."""
    from email.parser import BytesParser
    from io import BytesIO
    from zipfile import ZipFile
    url, digest = wheel
    with urllib.request.urlopen(url,timeout=60) as response:
        raw = response.read(64 * 1024**2)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Invalid torchaudio wheel digest")
    with ZipFile(BytesIO(raw)) as archive:
        name, = (n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        info = BytesParser().parsebytes(archive.read(name))
    reqs = [Requirement(r) for r in info.get_all("Requires-Dist", [])]
    specs = [str(r.specifier) for r in reqs if r.name == "torch" and
             (not r.marker or r.marker.evaluate({"python_version":PYTHON}))]
    if not specs:
        raise ValueError("Missing torchaudio dependency on torch")
    return SpecifierSet(",".join(specs))


def update_torch(registry, reports, changes):
    # Silero converts on both architectures. GigaAM exports on AMD64 and
    # verifies the resulting INT8 files on both targets.
    torch = cpu_wheels("torch")
    audio = cpu_wheels("torchaudio")
    old = Version(registry["silero_torch"])
    candidate = max((v for v,files in torch.items() if set(files)==set(CPUS)), default=old)
    reports.append(f"- Silero Torch CPU {old} → {candidate}")
    if candidate > old:
        registry["silero_torch"] = str(candidate)
        changes.append(f"Silero Torch CPU {candidate}")
        for path,cpu in zip(LOCKS[1:3],CPUS,strict=True):
            url,digest=torch[candidate][cpu]
            new=f"torch @ {url} --hash=sha256:{digest}"
            body,n=re.subn(r"(?m)^torch @ [^\n]+$",new,path.read_text())
            if n!=1:
                raise ValueError("Missing torch CPU pin")
            path.write_text(body)
    exp = registry["export_packages"]
    for av in sorted(audio,reverse=True):
        if av < Version(exp["torchaudio"]) or "x86_64" not in audio[av]:
            continue
        spec = audio_requirement(audio[av]["x86_64"])
        tv = max((v for v in torch if "x86_64" in torch[v] and v in spec
                  and v >= Version(exp["torch"])), default=None)
        if tv is None:
            continue
        reports.append(f"- GigaAM Torchaudio {av} требует torch{spec}, выбрано {tv}")
        for name,version in (("torch",tv),("torchaudio",av)):
            if str(version) != exp[name]:
                exp[name] = str(version)
                changes.append(f"{name} CPU {version}")
        return
    raise ValueError("No compatible GigaAM export wheels")


def hub_info(repo):
    data = get("https://huggingface.co/api/models/"+repo+"?blobs=true")
    tip = data["sha"]
    if not REV.fullmatch(tip):
        raise ValueError("Invalid Hub revision")
    # Read the immutable revision rather than racing a changed repository HEAD.
    pinned = get("https://huggingface.co/api/models/"+repo+"/revision/"+tip+"?blobs=true")
    if pinned["sha"] != tip:
        raise ValueError("Hub revision mismatch")
    return tip, {f["rfilename"]: f for f in pinned["siblings"]}


def hub_file(repo, rev, name, entry):
    if re.fullmatch(r"[A-Za-z0-9_.+ /-]+",name) is None or ".." in Path(name).parts or name.startswith("/"):
        raise ValueError("Unsafe model filename")
    lfs=entry.get("lfs")
    size=entry.get("size")
    if lfs:
        digest=lfs.get("sha256")
        size=lfs.get("size",size)
    else:
        digest,size2=digest_url(f"https://huggingface.co/{repo}/resolve/{rev}/{quote(name)}",maximum=100_000_000)
        if size is not None and size != size2:
            raise ValueError("Hub size mismatch")
        size=size2
    if not SHA.fullmatch(digest or "") or not isinstance(size,int) or not 0<size<=3_000_000_000:
        raise ValueError("Invalid Hub file metadata")
    return {"sha256":digest,"size":size}


def update_small(reports,changes):
    from ruaccent_models import FILES, REPO, validate
    path = Path("runtime/ruaccent_models.json")
    old, previous = validate(json.loads(path.read_text()))
    tip, files = hub_info(REPO)
    reports.append(f"- RUAccent Small {old} → {tip}")
    if tip == old:
        return
    selected = {n for n in files if n.startswith(("homograph_small/","stress_small/"))
                or n == "stress_patch.json.gz"}
    if selected != FILES:
        raise ValueError("Review changed RUAccent Small inventory")
    updated = {n:hub_file(REPO,tip,n,files[n]) for n in sorted(FILES)}
    data = {"revision":tip,"files":updated}
    validate(data)
    if updated != previous:
        path.write_text(json.dumps(data,indent=2)+"\n")
        changes.append("RUAccent Small "+tip[:12])


def update_hub(registry,reports,changes,edge=True,asr=True):
    path=Path("runtime/gigaedge_models.json")
    lock=json.loads(path.read_text())
    for item in registry["gigaedge"] if edge else ():
        repo=item["repository"]
        old=lock[repo]
        tip,files=hub_info(repo)
        reports.append(f"- {repo}: {old['revision']} → {tip}")
        if tip==old["revision"]:
            continue
        selected={name:hub_file(repo,tip,name,entry) for name,entry in files.items()
                  if any(name.startswith(p) for p in item["prefixes"]) and not name.endswith("/")}
        if not set(old["files"]).issubset(selected):
            raise ValueError(f"{repo}: missing required model resources")
        if repo=="ai-sage/GigaEdge-Models":
            from check_frontend_inputs import verify_giga_catalog
            verify_giga_catalog(selected)
        lock[repo]={"revision":tip,"files":selected}
        path.write_text(json.dumps(lock,indent=2)+"\n")
        changes.append(f"{repo} {tip[:12]}")
    if not asr:
        return
    path=Path("runtime/gigaam.py")
    body=path.read_text()
    old=re.search(r'^REVISION = "([0-9a-f]{40})"',body,re.M)[1]
    repo=registry["gigaam_v3"]["repository"]
    tip,files=hub_info(repo)
    reports.append(f"- {repo}: {old} → {tip}")
    if tip!=old:
        hashes=ast.literal_eval(re.search(r"(?ms)^HASHES = (\{.*?^\})",body)[1])
        updated={name:hub_file(repo,tip,name,files[name])["sha256"] for name in hashes}
        body=re.sub(r'^REVISION = "[0-9a-f]{40}"',f'REVISION = "{tip}"',body,flags=re.M)
        body=re.sub(r"(?ms)^HASHES = \{.*?^\}", "HASHES = "+json.dumps(updated,indent=4),body)
        path.write_text(body)
        changes.append(f"GigaAM v3 {tip[:12]}")


def model_generations(source):
    tree=ast.parse(source)
    model_names=set()
    for node in ast.walk(tree):
        if isinstance(node,ast.Constant) and isinstance(node.value,str):
            if re.fullmatch(r"v[0-9]+_(?:ctc|rnnt)",node.value):
                model_names.add(node.value)
    return sorted({int(m.split("_")[0][1:]) for m in model_names
                   if m.endswith("_ctc") and m.replace("_ctc","_rnnt") in model_names and 4<=int(m.split("_")[0][1:])<=99})


def dependency_range(package,version,dependency,cache):
    info = pypi(package,cache)["info"]
    if info["version"] != version:
        info = get(f"https://pypi.org/pypi/{package}/{version}/json")["info"]
    constraints = []
    for line in info.get("requires_dist") or ():
        req = Requirement(line)
        if req.name.lower() == dependency and (not req.marker or req.marker.evaluate({"python_version":PYTHON})):
            constraints.append(str(req.specifier))
    return SpecifierSet(",".join(constraints))


def update_sdk_and_export(registry,reports,changes,cache,edge=True,asr=True):
    import base64
    if edge:
        sdk=registry["sdk"]; tip=revision(sdk["repository"])
        reports.append(f"- GigaEdge SDK: {sdk['revision']} → {tip}")
        if tip!=sdk["revision"]:
            old=sdk["revision"];sdk["revision"]=tip
            notice=Path("THIRD_PARTY_NOTICES")
            notice.write_text(notice.read_text().replace(old,tip))
            changes.append("GigaEdge SDK "+tip[:12])
    if not asr:
        return []
    # Export tools are build-only. Their compatibility is verified by export/regression CI.
    exp=registry["export_packages"]
    for name,old in sorted(exp.items(), key=lambda item: item[0]=="omegaconf"):
        if name in {"torch","torchaudio"} or any(p != LOCKS[-1] for p,_,_ in lock_pins().get(name,())):
            continue
        info=pypi(name,cache)
        versions=version_candidates(info,old,cpus=("x86_64",))
        if name=="omegaconf":
            spec=dependency_range("hydra-core",exp["hydra-core"],name,cache)
            candidate=next((v for v in versions if v[0] in spec),None)
            chosen=candidate[0] if candidate else old
            if chosen not in spec:
                raise ValueError("Incompatible hydra-core and omegaconf")
            reports.append(f"- hydra-core {exp['hydra-core']} требует omegaconf{spec}, выбрано {chosen}")
        else:
            candidate=next(versions,None)
        reports.append(f"- Export {name}: {old} → {info['info']['version']}")
        if candidate:
            exp[name]=candidate[0]
            changes.append(f"export {name} {candidate[0]}")
    g=registry["gigaam"]; tip=revision(g["repository"]); wrapper=revision(g["wrapper_repository"])
    new=base64.b64decode(api(g["repository"]+"/contents/gigaam/__init__.py?ref="+tip)["content"]).decode()
    generations=model_generations(new)
    reports.append(f"- GigaAM source {g['revision']} → {tip}; поколения {generations}; onnx-asr source {g['wrapper_revision']} → {wrapper}")
    # Re-export whenever official source/wrapper changes or the export stack changes.
    old_gens=set(g["generations"])
    if not old_gens.issubset(generations):
        raise ValueError("GigaAM upstream stopped advertising an existing generation")
    model_changed=tip!=g["revision"] or wrapper!=g["wrapper_revision"] or set(generations)!=old_gens
    export_changed=any(c.startswith(("export ","onnx-asr ","onnxruntime ","numpy ","torch CPU ","torchaudio CPU ")) for c in changes)
    if model_changed or export_changed:
        g.update(revision=tip,wrapper_revision=wrapper,generations=generations)
        changes.append("GigaAM export "+", ".join("v"+str(v) for v in generations))
        return generations
    return []


def update_base(registry,reports,changes):
    base=registry["python_base"]
    out=subprocess.check_output(["docker","buildx","imagetools","inspect",base["tag"]],text=True,timeout=90)
    digest=re.search(r"(?m)^Digest:\s+(sha256:[0-9a-f]{64})$",out)[1]
    data=json.loads(subprocess.check_output(["docker","buildx","imagetools","inspect","--raw",base["tag"]+"@"+digest],timeout=90))
    platforms={m["platform"]["architecture"] for m in data["manifests"] if m.get("platform",{}).get("os")=="linux"}
    if not {"amd64","arm64"}.issubset(platforms):
        raise ValueError("Python image missing target CPU")
    reports.append(f"- Python Bookworm: {base['digest']} → {digest}")
    if digest!=base["digest"]:
        base["digest"]=digest
        changes.append("Python Bookworm "+digest[:19])


def security_report(registry,reports):
    """Report known PyPI advisories without installing any scanner into HAOS."""
    queries=[]
    names=[]
    locked=lock_pins()
    for name, entries in locked.items():
        version=max((v for _,v,_ in entries),key=Version)
        names.append(f"{name} {version}")
        queries.append({"package":{"ecosystem":"PyPI","name":name},"version":version})
    req=urllib.request.Request("https://api.osv.dev/v1/querybatch",
            json.dumps({"queries":queries}).encode(),{"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req,timeout=60) as f:
            results=json.load(f)["results"]
        found=0
        for name,result in zip(names,results,strict=True):
            ids=[v["id"] for v in result.get("vulns",[])]
            if ids:
                found+=len(ids);reports.append(f"- OSV {name}: {', '.join(ids)}")
        reports.append(f"- OSV: {found} известных записей для закреплённых PyPI пакетов")
    except Exception as exc:
        reports.append(f"- OSV: проверка не завершена ({type(exc).__name__})")


def scan(pins,reports,changes,scope="all"):
    if scope not in {"all","voice","accent","python","edge","asr","base"}:
        raise ValueError("Invalid update scope")
    registry=json.loads(REGISTRY.read_text())
    cache={}
    if scope in ("all","accent"):
        update_small(reports,changes)
    if scope in ("all","python"):
        update_locks(pins,registry,reports,changes,cache)
        update_torch(registry,reports,changes)
        security_report(registry,reports)
    if scope in ("all","edge","asr"):
        update_hub(registry,reports,changes,edge=scope in ("all","edge"),asr=scope in ("all","asr"))
    coupled=scope=="python" and any(c.startswith(("onnx-asr ","onnxruntime ","numpy ","torch CPU ","torchaudio CPU ")) for c in changes)
    generations=update_sdk_and_export(registry,reports,changes,cache,
          edge=scope in ("all","edge"),asr=scope in ("all","asr") or coupled)
    if scope in ("all","base"):
        update_base(registry,reports,changes)
    REGISTRY.write_text(json.dumps(registry,indent=2)+"\n")
    return generations

