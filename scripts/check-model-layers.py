"""Require actual layer reuse for every unchanged set of weights, even on a cold builder."""
import json
import subprocess
import sys


def inspect(ref):
    return json.loads(subprocess.check_output(["docker", "image", "inspect", ref]))[0]


old, new, base = map(inspect, sys.argv[1:])
assert old["Architecture"] == new["Architecture"] == base["Architecture"]
layers = new["RootFS"]["Layers"]
prefix = base["RootFS"]["Layers"]
assert layers[:len(prefix)] == prefix
bundles = layers[len(prefix):len(prefix) + 3]
assert len(set(bundles)) == 3
for family, digest in zip(("alisa", "edge", "stress"), bundles, strict=True):
    label = "io.pulsar." + family
    key = new["Config"]["Labels"][label]
    assert len(key) == 64
    reused = key == old["Config"]["Labels"].get(label)
    if reused and digest not in old["RootFS"]["Layers"]:
        raise RuntimeError(f"Unchanged {family} weights produced a new layer")
    print("BUNDLED", family, digest, "reused" if reused else "new")
