"""Local, pinned GigaAM v3/v4 INT8 model. No model hub or remote Python code."""

import hashlib
import json
import tarfile
import shutil
import tempfile
import time
import urllib.request
from pathlib import Path

REVISION = "7f6d12bba540bd0b3bb1c198ad18d7e5b0f043c2"
BASE = f"https://huggingface.co/istupakov/gigaam-v3-onnx/resolve/{REVISION}/"
HASHES = {
    "LICENSE.txt": "f00de6715714c7a63d08639cdbfaa40224eefc407302614bd19f1a8b98c875aa",
    "config.json": "a1f7fafb2f1c5ebc540390e9236370bbb2cdf38eb3b680c6981f10fd35bd2899",
    "v3_ctc.int8.onnx": "ceb61454e2e1a2dec5872cbac1de0fe0a4271d1148f6b26b5bda53ff30a12acd",
    "v3_e2e_ctc.int8.onnx": "2e3fcb7a7b66030336fd10c2fcfb033bd1dc7e1bf238fe5cfd83b1d0cfc9d28e",
    "v3_e2e_ctc_vocab.txt": "142de7570b3de5b3035ce111a89c228e80e6085273731d944093ddf24fa539cd",
    "v3_e2e_rnnt_decoder.int8.onnx": "89014e134865615b91e037157e46e389b1271e6072460efc010ea08e61e23146",
    "v3_e2e_rnnt_encoder.int8.onnx": "4e0e076a6076cd110277e529b8ac8f32cd5297f7fbebad5341ae8ddb7d00817b",
    "v3_e2e_rnnt_joint.int8.onnx": "ade116563dbf66e503b0994efab6b5861412743e52bf31c39fc3fffa3783d5d1",
    "v3_e2e_rnnt_vocab.txt": "39abae20e692998290c574e606f11a9edef2902a1995463fcff63d1490cf22b7",
    "v3_rnnt_decoder.int8.onnx": "b9ad90cf00a5619d7fe23b054d307406d8ab37b4b1556857690a65c2aba36c30",
    "v3_rnnt_encoder.int8.onnx": "fee39808a937beb46e870bb45c306e89e587f5b57db85c6c7627adcd30b767b8",
    "v3_rnnt_joint.int8.onnx": "343e49187edf9afce666b8e37e43b976a67861723d113bdc59e79ec5be796491",
    "v3_vocab.txt": "a9143c30844d3c0bee3e9e927e4084774eb1b9eeaafc473b2c4521e4911a7c07",
}
MODELS = {
    "GigaAM v3 CTC": "v3_ctc",
    "GigaAM v3 E2E CTC": "v3_e2e_ctc",
    "GigaAM v3 RNN-T": "v3_rnnt",
    "GigaAM v3 E2E RNN-T": "v3_e2e_rnnt",
}
MODELS.update({
    "GigaAM v4 CTC": "v4_ctc",
    "GigaAM v4 E2E CTC": "v4_e2e_ctc",
    "GigaAM v4 RNN-T": "v4_rnnt",
    "GigaAM v4 E2E RNN-T": "v4_e2e_rnnt",
})
V4_REVISION = "323ca6982c2238f9a7dd728e769dce09e1bcb908"
V4_RELEASE = "models-gigaam-v4-323ca6982c22-8e6d24701852"
V4_BASE = f"https://github.com/vevsvevs/pulsar-tts-stt/releases/download/{V4_RELEASE}/"
V4_MANIFEST = "8e6d24701852f6ab6dc721bd998e65abfc1a2b025eb8b2fecc57a175cc8dfe69"
V4_ARCHIVES = {
    "v4_ctc": ("95d34b83302a8496160561e9f4c729f461ef3e884c59d1d620b5f150621f1a90", 159802492),
    "v4_e2e_ctc": ("a6302578138b7b9d5a521aedea2261cb97096f3fde324a77f3ec6e568f9c9aca", 159802939),
    "v4_rnnt": ("662e3f0aad761943fb54b8eb8fb8e39f2e399be2aa3b5552d24e0174436f3e22", 163692140),
    "v4_e2e_rnnt": ("58b4340eb6cdbd6f9a398bdc2a31a6422a05ce893fb0ed3dbb12543c7b3d3012", 163669859),
}
V4_PARTS = {
    "v4_ctc": ("v4_ctc_vocab.txt", "v4_ctc"),
    "v4_e2e_ctc": ("v4_ctc_e2e_vocab.txt", "v4_ctc"),
    "v4_rnnt": ("v4_rnnt_vocab.txt", "v4_rnnt_encoder", "v4_rnnt_decoder", "v4_rnnt_joint"),
    "v4_e2e_rnnt": ("v4_rnnt_e2e_vocab.txt", "v4_rnnt_encoder", "v4_rnnt_e2e_decoder", "v4_rnnt_e2e_joint"),
}
# Later generations and refreshed exports are data, not hardcoded branches.
# The built-in v4 pins remain as the backwards-compatible initial bundle.
EXPORTED = json.loads(Path(__file__).with_name("gigaam_catalog.json").read_text())["exports"]
for generation, bundle in sorted(EXPORTED.items(), key=lambda item: int(item[0])):
    for key, parts in bundle["parts"].items():
        V4_PARTS[key] = tuple(parts)
        suffix = key.split("_", 1)[1]
        MODELS[f"GigaAM v{generation} " + {
            "ctc": "CTC", "e2e_ctc": "E2E CTC", "rnnt": "RNN-T", "e2e_rnnt": "E2E RNN-T"
        }[suffix]] = key
DEFAULT = next(iter(MODELS))
ALIASES = {key.removeprefix("v3_"): label for label, key in MODELS.items()}
ALIASES.update({key: label for label, key in MODELS.items()})


def bundle_spec(key):
    generation = key.split("_", 1)[0].removeprefix("v")
    if generation in EXPORTED:
        spec = EXPORTED[generation]
        return (spec["revision"], f"https://github.com/vevsvevs/pulsar-tts-stt/releases/download/{spec['release']}/",
                spec["manifest_sha256"], spec["manifest_size"], tuple(spec["archives"][key]))
    return V4_REVISION, V4_BASE, V4_MANIFEST, 5166, V4_ARCHIVES[key]


CACHE = Path("/data/gigaam")


def files(key):
    if key in V4_PARTS:
        vocab, *parts = V4_PARTS[key]
        return ["LICENSE.txt", "config.json", vocab, *(p + ".int8.onnx" for p in parts), "manifest.json"]
    vocab = key if "e2e" in key else "v3"
    parts = ("_encoder", "_decoder", "_joint") if key.endswith("rnnt") else ("",)
    return [
        "LICENSE.txt",
        "config.json",
        vocab + "_vocab.txt",
        *(key + p + ".int8.onnx" for p in parts),
    ]


def verified(path, digest):
    if not path.is_file() or path.is_symlink():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def fetch(path, digest, base=BASE, size=None):
    tmp = path.with_suffix(".part")
    for attempt in range(3):
        try:
            with (
                urllib.request.urlopen(base + path.name, timeout=40) as response,
                tmp.open("wb") as stream,
            ):
                if not response.url.startswith("https://"):
                    raise ValueError("STT requires HTTPS")
                from model_store import progress
                progress(base + path.name, 0)
                remaining = size
                while chunk := response.read(1024 * 1024):
                    if remaining is not None:
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError("STT archive size mismatch")
                    stream.write(chunk)
                    progress(base + path.name, stream.tell())
                if remaining not in (None, 0):
                    raise ValueError("STT archive size mismatch")
            if not verified(tmp, digest):
                raise ValueError("STT SHA-256 mismatch: " + path.name)
            tmp.replace(path)
            return
        except (OSError, ValueError, EOFError):
            if attempt == 2:
                raise
            time.sleep(2**attempt)
        finally:
            tmp.unlink(missing_ok=True)


def v4_spec(folder, key):
    manifest = folder / "manifest.json"
    revision, _, digest, _, _ = bundle_spec(key)
    if not verified(manifest, digest):
        raise ValueError("STT manifest SHA-256 mismatch")
    data = json.loads(manifest.read_text())
    spec = data["models"][key]["files"]
    if data["gigaam_revision"] != revision or set(spec) != set(files(key)) - {"manifest.json"}:
        raise ValueError("STT manifest mismatch")
    return spec


def stage_v4(incoming, key):
    # The archive and its manifest must match independently pinned digests.
    # Do not let tarfile extract links, absolute paths or unexpected entries.
    _, base, manifest_hash, manifest_size, (digest, size) = bundle_spec(key)
    fetch(incoming / "manifest.json", manifest_hash, base, manifest_size)
    spec = v4_spec(incoming, key)
    archive = incoming / (key + ".tar.gz")
    fetch(archive, digest, base, size)
    seen = set()
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            if member.isdir() and member.name.rstrip("/") == key:
                continue
            prefix = key + "/"
            if not member.isfile() or not member.name.startswith(prefix):
                raise ValueError("Unexpected STT archive entry")
            name = member.name[len(prefix):]
            if name not in spec or name in seen or member.size != spec[name]["size"]:
                raise ValueError("Unexpected STT model file")
            with bundle.extractfile(member) as src, (incoming / name).open("xb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            seen.add(name)
    archive.unlink()
    if seen != set(spec):
        raise ValueError("Incomplete STT archive")


def valid(folder, key):
    if not folder.is_dir() or folder.is_symlink():
        return False
    if key in V4_PARTS:
        try:
            spec = v4_spec(folder, key)
            return all(verified(folder / name, meta["sha256"]) and
                       (folder / name).stat().st_size == meta["size"]
                       for name, meta in spec.items())
        except (OSError, ValueError, KeyError, TypeError):
            return False
    return all(verified(folder / name, HASHES[name]) for name in files(key))


def remove(item):
    if item.is_symlink() or not item.is_dir():
        item.unlink(missing_ok=True)
    else:
        shutil.rmtree(item)


def cached(root=CACHE):
    """Return the last intact cache if an explicitly requested update failed."""
    if not root.is_dir() or root.is_symlink():
        return None
    # The previously selected, verified variant was touched on successful selection.
    def last_use(key):
        folder = root / key
        return folder.stat().st_mtime_ns if not folder.is_symlink() and folder.is_dir() else 0
    for key in sorted(MODELS.values(), key=last_use, reverse=True):
        folder = root / key
        try:
            if valid(folder, key):
                return key, folder
        except OSError:
            continue
    return None


def prepare(key, enabled, root=CACHE, *, retain=False):
    if key not in MODELS.values():
        raise ValueError("Unknown STT model")
    if root.is_symlink():
        raise ValueError("STT cache must not be a symlink")
    if not enabled:
        if not retain and root.is_dir():
            for item in root.iterdir():
                remove(item)
        return None
    root.mkdir(parents=True, exist_ok=True)
    folder = root / key
    names = files(key)
    # Never remove the previous verified model while downloading. Reuse healthy
    # files in the requested model only; the staging directory is on the same FS.
    if not valid(folder, key):
        with tempfile.TemporaryDirectory(prefix=".incoming-", dir=root) as work:
            incoming = Path(work) / key
            incoming.mkdir()
            if key in V4_PARTS:
                print("Pulsar STT · загрузка проверенного INT8-архива", key, flush=True)
                stage_v4(incoming, key)
            else:
                for name in names:
                    current = folder / name
                    path = incoming / name
                    if not folder.is_symlink() and verified(current, HASHES[name]):
                        shutil.copyfile(current, path)
                    else:
                        print("Pulsar STT · загрузка", name, flush=True)
                        fetch(path, HASHES[name])
            if not valid(incoming, key):
                raise ValueError("STT staging verification failed")
            # Rename a corrupt same-name folder out of the way; restore it if
            # installation fails. The previous different model is never touched.
            previous = Path(work) / "old"
            if folder.exists() or folder.is_symlink():
                folder.rename(previous)
            try:
                incoming.rename(folder)
            except BaseException:
                if previous.exists() or previous.is_symlink():
                    previous.rename(folder)
                raise
    # The complete verified model is now selected. Remove only obsolete entries.
    for item in root.iterdir():
        if not retain and item != folder:
            remove(item)
    for item in folder.iterdir():
        if item.name not in names or item.is_symlink():
            remove(item)
    return folder


def load(key, folder, threads):
    import onnx_asr
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    opts.enable_mem_pattern = False
    opts.enable_cpu_mem_arena = False
    if not getattr(opts, "_lite", False):
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    opts.add_session_config_entry("session.disable_prepacking", "1")
    return onnx_asr.load_model(
        "gigaam-" + key.replace("_", "-"),
        path=folder,
        quantization="int8",
        sess_options=opts,
        providers=["CPUExecutionProvider"],
    )
