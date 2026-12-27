"""Recover the /opt entry of each original COPY --link layer independently.

The merged image only exposes the last timestamp. Older beta images had no
label for these times, and a fresh implicit /opt changes the whole layer ID.
"""
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


def parent_times(archive, paths):
    (manifest,) = json.load(archive.extractfile("manifest.json"))
    cfg = json.load(archive.extractfile(manifest["Config"]))
    history = [h for h in cfg["history"] if not h.get("empty_layer")]
    result = {}
    for step, blob in zip(history, manifest["Layers"], strict=True):
        for family, path in paths.items():
            if not step.get("created_by", "").startswith(f"COPY /opt/{path}/ /opt/{path}/ "):
                continue
            with tarfile.open(fileobj=archive.extractfile(blob), mode="r|*") as layer:
                parent = layer.next()
                if not parent or parent.name != "opt" or not parent.isdir() or family in result:
                    raise ValueError(f"Unexpected {family} layer layout")
                result[family] = int(parent.mtime)
    if result.keys() != paths.keys():
        raise ValueError("Missing original model layer metadata")
    return result


def main():
    image, *families = sys.argv[1:]
    names = {"edge": "gigaedge", "stress": "stress"}
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "old.tar"
        subprocess.run(["docker", "image", "save", "-o", str(path), image], check=True)
        with tarfile.open(path) as archive:
            times = parent_times(archive, {key: names[key] for key in families})
    for key, value in times.items():
        print(f"{key.upper()}_PARENT_TIME={value}")


if __name__ == "__main__":
    main()
