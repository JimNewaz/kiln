"""Content-addressed blob store for transcripts and artifacts.

Blobs are gzip-compressed and named by the SHA-256 of their *uncompressed*
content, so storing the same transcript twice costs nothing. Writes go to a temp
file and are renamed into place, so a crash never leaves a half-written blob.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

_CHUNK = 1 << 20


class BlobStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, digest: str) -> Path:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError(f"not a sha256 digest: {digest!r}")
        return self.root / digest[:2] / f"{digest}.gz"

    def put_bytes(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        dest = self._path(digest)
        if not dest.exists():
            self._write(dest, lambda f: f.write(data))
        return digest

    def put_file(self, src: Path) -> str:
        h = hashlib.sha256()
        with src.open("rb") as f:
            while chunk := f.read(_CHUNK):
                h.update(chunk)
        digest = h.hexdigest()
        dest = self._path(digest)
        if not dest.exists():

            def copy(out: gzip.GzipFile) -> None:
                with src.open("rb") as f:
                    shutil.copyfileobj(f, out, _CHUNK)

            self._write(dest, copy)
        return digest

    def get(self, digest: str) -> bytes:
        with gzip.open(self._path(digest), "rb") as f:
            return f.read()

    def exists(self, digest: str) -> bool:
        return self._path(digest).exists()

    def size_bytes(self) -> int:
        if not self.root.exists():
            return 0
        return sum(p.stat().st_size for p in self.root.rglob("*.gz"))

    def _write(self, dest: Path, fill: Callable[[gzip.GzipFile], object]) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb") as gz:
                fill(gz)
            os.replace(tmp, dest)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
