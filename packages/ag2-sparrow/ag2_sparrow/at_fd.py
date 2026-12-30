"""Byte-exact positional reads from open files."""
import os

NATIVE = os.name != "nt"
BINARY = getattr(os, "O_BINARY", 0)


def pread(fd: int, n: int, offset: int) -> bytes:
    """Read at most n bytes at offset. On Windows use a dedicated fd because its position moves."""
    if NATIVE:
        return os.pread(fd, n, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    chunks = []
    while n > 0:
        chunk = os.read(fd, n)
        if not chunk:
            break
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)
