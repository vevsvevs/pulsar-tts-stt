"""Проверки распаковки с подписанным в Git перечнем и отдельной суммой архива."""

import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from tools import prepare


class BuildContextTest(unittest.TestCase):
    def test_explicit_docker_sources_in_allowlist(self):
        import re
        import fnmatch
        folder = Path(__file__).resolve().parents[1] / "pulsar"
        rules = (folder / "Dockerfile.dockerignore").read_text().splitlines()
        allowed = [r[1:] for r in rules if r.startswith("!")]
        dockerfile = (folder / "Dockerfile").read_text()
        sources = re.findall(r"--mount=type=bind,source=([^, ]+)", dockerfile)
        for line in dockerfile.splitlines():
            if line.startswith("COPY "):
                # --link changes layer reuse, not the set of build inputs.
                fields = line.split()[1:-1]
                if fields and fields[0] == "--link":
                    fields = fields[1:]
                if fields and not fields[0].startswith("--from="):
                    sources.extend(fields)
        for path in sources:
            self.assertTrue(any(fnmatch.fnmatchcase(path, rule) or
                                (path.endswith("/") and rule.startswith(path))
                                for rule in allowed), path)


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "archive.tar.gz"
        self.dest = self.root / "out"

    def bundle(self, *files):
        with tarfile.open(self.path, "w:gz") as archive:
            for name, kind, body in files:
                info = tarfile.TarInfo(name)
                info.type = kind
                if kind in (tarfile.LNKTYPE, tarfile.SYMTYPE):
                    info.linkname = "../outside"
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
        return prepare.digest(self.path)

    manifest = b'{"files":{}}'
    valid = ("manifest.json", tarfile.REGTYPE, manifest)

    def test_hash_before_unpack(self):
        self.bundle(self.valid)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            prepare.unpack(self.path, "0" * 64, self.dest, self.manifest)
        self.assertFalse(self.dest.exists())

    def test_invalid_tar(self):
        for entry in (
            (),
            (self.valid, self.valid),
            (("../outside", tarfile.REGTYPE, b"x"),),
            ((str(self.root / "outside"), tarfile.REGTYPE, b"x"),),
            (("manifest.json", tarfile.SYMTYPE, self.manifest),),
            (("manifest.json", tarfile.LNKTYPE, self.manifest),),
            (("manifest.json", tarfile.REGTYPE, b"x" * len(self.manifest)),),
            (("manifest.json", tarfile.REGTYPE, b"short"),),
            (self.valid, ("extra", tarfile.REGTYPE, b"extra")),
        ):
            checksum = self.bundle(*entry)
            with self.subTest(checksum=checksum), self.assertRaises(ValueError):
                prepare.unpack(self.path, checksum, self.root / checksum, self.manifest)
            self.assertFalse((self.root / "outside").exists())

    def test_destination_must_be_new(self):
        checksum = self.bundle(self.valid)
        prepare.unpack(self.path, checksum, self.dest, self.manifest)
        self.assertEqual((self.dest / "manifest.json").read_bytes(), self.manifest)
        with self.assertRaises(FileExistsError):
            prepare.unpack(self.path, checksum, self.dest, self.manifest)
