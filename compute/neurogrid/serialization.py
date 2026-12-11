"""Canonical JSON and artifact digests shared by proof backends."""

import json
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def digest_file(path: Path, *, block_size: int | None = None) -> str:
    if block_size is not None and block_size < 1:
        raise ValueError("Digest read block size must be positive")
    with path.open("rb") as data:
        if block_size is None:
            return file_digest(data, "sha256").hexdigest()
        digest = sha256()
        while block := data.read(block_size):
            digest.update(block)
        return digest.hexdigest()


def write_json(path: Path, value: Any) -> None:
    with path.open("xb") as data:
        data.write(canonical(value))


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))
