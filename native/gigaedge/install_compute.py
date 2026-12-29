"""Install private, independently layered llama.cpp shared objects by SONAME."""
import platform
import shutil
import subprocess
import sys
import os
from pathlib import Path


def elf(*args):
    return subprocess.check_output(['patchelf', *args], text=True).strip()


def install(src, dest, pattern):
    names = set()
    for path in sorted(src.rglob(pattern)):
        if not path.is_file() or path.is_symlink():
            continue
        name = elf('--print-soname', path)
        if not name or Path(name).name != name or name in names:
            raise ValueError(f'Invalid or duplicate shared object {name}')
        names.add(name)
        dest.mkdir(exist_ok=True, parents=True)
        target = dest/name
        shutil.copyfile(path, target)
        subprocess.run(['strip', '--strip-unneeded', target], check=True)
        # Discard SDK build paths so dependencies resolve in the private tree.
        elf('--remove-rpath', target)
        target.chmod(0o755)
        os.utime(target, (0, 0))
    if not names:
        raise ValueError(f'Missing {pattern} in {src}')
    return names


def main(build, dest):
    if dest.exists():
        shutil.rmtree(dest)
    libs = build/'install/lib'
    install(libs, dest, 'libllama.so*')
    kernels = install(libs, dest, 'libggml*.so*')
    if platform.machine() == 'x86_64':
        fast = install(build/'v3/bin', dest/'glibc-hwcaps/x86-64-v3', 'libggml-cpu.so*')
        if not fast.issubset(kernels):
            raise ValueError('CPU libraries must have matching ABI names')
    files = sorted(str(f.relative_to(dest)) for f in dest.rglob('*') if f.is_file())
    with (dest/'SHA256SUMS').open('w') as stream:
        subprocess.run(['sha256sum', *files], cwd=dest, stdout=stream, check=True)
    for entry in [dest, dest/'SHA256SUMS', *dest.rglob('*')]:
        os.utime(entry, (0, 0))


if __name__ == '__main__':
    main(*map(Path, sys.argv[1:]))
