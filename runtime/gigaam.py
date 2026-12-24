"""One local, pinned GigaAM v3 INT8 model. No model hub or remote Python code."""

import hashlib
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
DEFAULT = next(iter(MODELS))
ALIASES = {key.removeprefix("v3_"): label for label, key in MODELS.items()}
CACHE = Path("/data/gigaam")


def files(key):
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


def fetch(path, digest):
    tmp = path.with_suffix(".part")
    for attempt in range(3):
        try:
            with (
                urllib.request.urlopen(BASE + path.name, timeout=40) as response,
                tmp.open("wb") as stream,
            ):
                if not response.url.startswith("https://"):
                    raise ValueError("STT requires HTTPS")
                shutil.copyfileobj(response, stream, 1024 * 1024)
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


def valid(folder, key):
    return folder.is_dir() and not folder.is_symlink() and all(
        verified(folder / name, HASHES[name]) for name in files(key)
    )


def remove(item):
    if item.is_symlink() or not item.is_dir():
        item.unlink(missing_ok=True)
    else:
        shutil.rmtree(item)


def cached(root=CACHE):
    """Return the last intact cache if an explicitly requested update failed."""
    if not root.is_dir() or root.is_symlink():
        return None
    for key in MODELS.values():
        folder = root / key
        try:
            if valid(folder, key):
                return key, folder
        except OSError:
            continue
    return None


def prepare(key, enabled, root=CACHE):
    if key not in MODELS.values():
        raise ValueError("Unknown STT model")
    if root.is_symlink():
        raise ValueError("STT cache must not be a symlink")
    if not enabled:
        if root.is_dir():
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
        if item != folder:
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
