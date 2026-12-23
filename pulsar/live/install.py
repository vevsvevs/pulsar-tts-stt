"""Install the pinned official standalone Codex CLI at image build time."""
import hashlib
import pathlib
import platform
import shutil
import tarfile
import tempfile
import urllib.request

arch = platform.machine()
digest = {
    "aarch64": "4ed8e88d543f90fb5d695303f739f3ec50a515cf1d8cf04f6c24e3d5c9b7409c",
    "x86_64": "5e71d014a798f154f0bf569f7b3b580b6506ddc3981fadbe8c7947c9bb8ea008",
}[arch]
name = f"codex-{arch}-unknown-linux-musl"
url = f"https://github.com/openai/codex/releases/download/rust-v0.180.0/{name}.tar.gz"
dest = pathlib.Path("/usr/local/bin/codex")
with tempfile.TemporaryFile() as tmp:
    with urllib.request.urlopen(url, timeout=90) as response:
        shutil.copyfileobj(response, tmp)
    tmp.seek(0)
    if hashlib.file_digest(tmp, "sha256").hexdigest() != digest:
        raise ValueError("Codex checksum mismatch")
    tmp.seek(0)
    with tarfile.open(fileobj=tmp) as archive, dest.open("wb") as target:
        shutil.copyfileobj(archive.extractfile(name), target)
dest.chmod(0o755)
