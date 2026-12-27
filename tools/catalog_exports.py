"""Publish verified GigaAM files as content-addressed OCI layers."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from gigaam_export import variants, hash_file

PACKAGE = "vevsvevs/pulsar-tts-stt-models"


def publish(generation, exported, registry, catalog):
    source = exported / f"v{generation}"
    manifest = source / "manifest.json"
    data = json.loads(manifest.read_text())
    rev = registry["gigaam"]["revision"]
    wrapper = registry["gigaam"]["wrapper_revision"]
    if (data["gigaam_revision"], data["onnx_asr_revision"], data["generation"]) != (rev, wrapper, generation):
        raise ValueError("Wrong export identity")
    selected = variants(generation)
    if set(data["models"]) != set(selected):
        raise ValueError("Incomplete export")
    digest = hash_file(manifest)
    tag = f"gigaam-v{generation}-{digest}"
    ref = f"ghcr.io/{PACKAGE}:{tag}"
    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        shutil.copyfile(manifest, work / "manifest.json")
        shutil.copyfile(exported / "export-packages.txt", work / "export-packages.txt")
        for key, (_, vocab, parts) in selected.items():
            files = data["models"][key]["files"]
            if set(files) != {"LICENSE.txt", "config.json", vocab, *(p+".int8.onnx" for p in parts)}:
                raise ValueError("Unexpected export file list")
            for name, info in files.items():
                path = source / key / name
                if path.is_symlink() or path.stat().st_size != info["size"] or hash_file(path) != info["sha256"]:
                    raise ValueError("Model verification failed: " + name)
                target = work / info["sha256"]
                if not target.exists():
                    shutil.copyfile(path, target)
        layers = {p.name: ("sha256:" + hash_file(p), p.stat().st_size) for p in work.iterdir()}
        subprocess.run(["oras", "push", "--artifact-type", "application/vnd.pulsar.gigaam.v1",
                        "--annotation", "org.opencontainers.image.source=https://github.com/vevsvevs/pulsar-tts-stt",
                        "--annotation", "org.opencontainers.image.created=1970-01-01T00:00:00Z",
                        ref, *sorted(layers)], cwd=work, check=True)
        remote = json.loads(subprocess.check_output(["oras", "manifest", "fetch", ref]))
        if {d["annotations"]["org.opencontainers.image.title"]: (d["digest"], d["size"])
                for d in remote["layers"]} != layers:
            raise ValueError("GHCR layer mismatch")
    catalog["exports"][str(generation)] = {
        "revision": rev, "wrapper_revision": wrapper, "package": PACKAGE,
        "manifest_sha256": digest, "manifest_size": manifest.stat().st_size,
        "files": {key: model["files"] for key, model in data["models"].items()},
        "parts": {key: [vocab, *parts] for key, (_, vocab, parts) in selected.items()}}
    return ref


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--exported", type=Path, default=Path("exported"))
    parser.add_argument("--plan", required=True)
    args = parser.parse_args()
    plan = json.loads(args.plan)
    registry = json.loads(Path("lite/update_sources.json").read_text())
    path = Path("runtime/gigaam_catalog.json")
    catalog = json.loads(path.read_text())
    for generation in plan:
        print(publish(generation, args.exported, registry, catalog))
    path.write_text(json.dumps(catalog, indent=2) + "\n")
    sys.path.insert(0, str(Path("runtime").resolve()))
    import settings
    for generation in plan:
        if sum(s.startswith(f"GigaAM v{generation} ") for s in settings.STT_MODELS) != len(variants(generation)):
            raise ValueError(f"Incomplete settings choices for GigaAM v{generation}")


if __name__ == "__main__":
    main()
