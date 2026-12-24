"""Content-addressed artifact blob store (sha256 verified)."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from typing import Any, BinaryIO

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class BlobError(ValueError):
    """Raised for invalid blob hashes or hash mismatches."""


class BlobStore:
    """Store blobs under `root/<sha[:2]>/<sha>` with atomic writes."""

    def __init__(self, root_dir: str) -> None:
        self.root_dir = os.path.abspath(root_dir)
        os.makedirs(self.root_dir, exist_ok=True)

    @staticmethod
    def validate_sha(sha256: str) -> str:
        value = sha256.strip().lower()
        if not _SHA_RE.match(value):
            raise BlobError(f"无效的 sha256: {sha256!r}")
        return value

    def path_for(self, sha256: str) -> str:
        sha = self.validate_sha(sha256)
        return os.path.join(self.root_dir, sha[:2], sha)

    def stat(self, sha256: str) -> dict[str, Any] | None:
        try:
            path = self.path_for(sha256)
        except BlobError:
            return None
        if not os.path.isfile(path):
            return None
        return {"sha256": sha256.lower(), "size": os.path.getsize(path)}

    def has(self, sha256: str) -> bool:
        return self.stat(sha256) is not None

    def put_bytes(self, data: bytes) -> tuple[str, int]:
        digest = hashlib.sha256(data).hexdigest()
        path = self.path_for(digest)
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path))
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                os.replace(tmp_path, path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        return digest, len(data)

    def put_stream(self, stream: BinaryIO, expected_sha: str) -> tuple[str, int]:
        """Stream a file-like object, verifying its sha256 before publishing."""
        expected = self.validate_sha(expected_sha)
        os.makedirs(os.path.join(self.root_dir, expected[:2]), exist_ok=True)
        final_path = self.path_for(expected)
        if os.path.exists(final_path):
            return expected, os.path.getsize(final_path)
        hasher = hashlib.sha256()
        size = 0
        fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(final_path))
        try:
            with os.fdopen(fd, "wb") as handle:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    size += len(chunk)
                    handle.write(chunk)
            actual = hasher.hexdigest()
            if actual != expected:
                raise BlobError(
                    f"blob sha256 不匹配: expected={expected} actual={actual}"
                )
            os.replace(tmp_path, final_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return expected, size

    def put_file(self, path: str) -> tuple[str, int]:
        hasher = hashlib.sha256()
        size = 0
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                size += len(chunk)
        digest = hasher.hexdigest()
        if not os.path.exists(self.path_for(digest)):
            with open(path, "rb") as handle:
                self.put_stream(handle, digest)
        return digest, size

    def read_bytes(self, sha256: str) -> bytes:
        with open(self.path_for(sha256), "rb") as handle:
            return handle.read()

    def open_path(self, sha256: str) -> str:
        return self.path_for(sha256)
