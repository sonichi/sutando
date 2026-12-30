"""Optional completion hint attached to the exact inode staged by result_publish.

Only affects the short settling wait. Missing attributes, unsupported volumes and
old writers all use the ordinary readiness check. No per-task side files.
"""
from __future__ import annotations

import hashlib
import os
import sys
from functools import lru_cache

_ATTR = b"user.sparrow.commit.v1"


@lru_cache(maxsize=1)
def _darwin():
    # Darwin has extra position and options arguments. Keep the library alive.
    import ctypes as c
    lib = c.CDLL(None, use_errno=True)
    args = (c.c_int, c.c_char_p, c.c_void_p, c.c_size_t, c.c_uint32, c.c_int)
    lib.fsetxattr.argtypes = lib.fgetxattr.argtypes = args
    lib.fsetxattr.restype = c.c_int
    lib.fgetxattr.restype = c.c_ssize_t
    return c, lib


def _set(fd: int, value: bytes) -> None:
    if sys.platform != "darwin":
        os.setxattr(fd, _ATTR, value)
        return
    c, lib = _darwin()
    if lib.fsetxattr(fd, _ATTR, value, len(value), 0, 0) != 0:
        raise OSError(c.get_errno(), "cannot mark staged result")


def _get(fd: int) -> bytes:
    if sys.platform != "darwin":
        return os.getxattr(fd, _ATTR)
    c, lib = _darwin()
    buf = c.create_string_buffer(192)
    size = lib.fgetxattr(fd, _ATTR, buf, len(buf), 0, 0)
    if size < 0:
        raise OSError(c.get_errno(), "no result hint")
    return buf.raw[:size]


def _tag(dev, ino, modified, digest):
    return f"{dev}:{ino}:{modified}:{digest}".encode("ascii")


def enabled():
    return sys.platform in ("linux", "darwin") and os.environ.get("SPARROW_ATOMIC_RESULTS") != "off"


def mark(fd: int, text: str) -> None:
    if enabled():
        st = os.fstat(fd)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        _set(fd, _tag(st.st_dev, st.st_ino, st.st_mtime_ns, digest))


def matches(path, identity) -> bool:
    if not enabled():
        return False
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        return ((st.st_dev, st.st_ino, st.st_mtime_ns) ==
                (identity.dev, identity.ino, identity.mtime_ns) and
                _get(fd) == _tag(identity.dev, identity.ino, identity.mtime_ns, identity.digest))
    finally:
        os.close(fd)
