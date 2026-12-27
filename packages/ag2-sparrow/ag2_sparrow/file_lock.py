"""Cross-platform advisory file-lock primitives for shared runtime state."""

from __future__ import annotations

import errno
import os
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ModuleNotFoundError:
    fcntl = None
    import msvcrt


_WIN_LOCK_OFFSET = 1 << 20
_POLL_SEC = 0.05


class LockTimeout(TimeoutError):
    """Another holder kept the lock past the caller's `timeout`."""


def lock_fd(fd: int, *, blocking: bool = True) -> None:
    """Lock one stable byte range (Windows) or the whole file (POSIX)."""
    if fcntl is not None:
        flags = fcntl.LOCK_EX
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(fd, flags)
        return
    os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if not blocking or exc.errno != errno.EACCES:
                raise
            time.sleep(0.05)


def try_lock_fd(fd: int) -> bool:
    """Take the exclusive lock without waiting: True when acquired, False when another holder has it."""
    try:
        lock_fd(fd, blocking=False)
        return True
    except OSError as exc:
        if isinstance(exc, BlockingIOError) or exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return False
        raise


def unlock_fd(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def lock_fd_within(fd: int, path: Path, timeout: "float | None") -> None:
    """Take the exclusive lock, waiting at most `timeout` seconds (None: indefinitely), else LockTimeout."""
    if timeout is None:
        lock_fd(fd)
        return
    deadline = time.monotonic() + timeout
    while not try_lock_fd(fd):
        if time.monotonic() >= deadline:
            raise LockTimeout(f"{path} still held by another process after {timeout:g}s")
        time.sleep(_POLL_SEC)


@contextmanager
def locked_file(path: Path, *, create_mode: int = 0o644, timeout: "float | None" = None):
    """Hold an exclusive lock for the duration of a transaction. With `timeout`, waits at most that
    many seconds for another holder, then raises LockTimeout; without it, waits indefinitely."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, create_mode)
    acquired = False
    try:
        lock_fd_within(fd, path, timeout)
        acquired = True
        yield fd
    finally:
        try:
            if acquired:
                unlock_fd(fd)
        finally:
            os.close(fd)
