"""Dropbox content hash: SHA-256 of the concatenated SHA-256 digests of 4 MiB blocks."""
import hashlib

BLOCK = 4 * 1024 * 1024


def content_hash_bytes(data: bytes) -> str:
    outer = hashlib.sha256()
    for i in range(0, len(data), BLOCK):
        outer.update(hashlib.sha256(data[i:i + BLOCK]).digest())
    return outer.hexdigest()


def content_hash_file(path) -> str:
    outer = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(BLOCK)
            if not block:
                break
            outer.update(hashlib.sha256(block).digest())
    return outer.hexdigest()
