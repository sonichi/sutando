"""Cross-platform advisory file-lock and file-sharing primitives for shared runtime state."""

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


def _fileno(fd) -> int:
    return fd if isinstance(fd, int) else fd.fileno()


def lock_fd(fd: int, *, blocking: bool = True, shared: bool = False) -> None:
    """Lock a file or descriptor. Shared holders can coexist only on POSIX.
    Windows serializes all holders on the same byte range."""
    fd = _fileno(fd)
    if fcntl is not None:
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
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
    fd = _fileno(fd)
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def open_movable(path: Path) -> int:
    """Keep a binary reader open while its file is moved and verified again."""
    if os.name != "nt":
        return os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    import _winapi as win

    # Share read, write and delete. The CRT's ordinary open omits delete sharing.
    share = 0x1 | 0x2 | 0x4
    open_reparse_point = 0x00200000
    handle = win.CreateFile(os.fspath(path), win.GENERIC_READ, share, 0,
                            win.OPEN_EXISTING, open_reparse_point, 0)
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        win.CloseHandle(handle)
        raise


class _Flock:
    """`fcntl.flock` and its flags over lock_fd / unlock_fd, for a module that keeps its fcntl lines.
    Unlike flock, taking a lock this descriptor already holds waits, and unlocking a free one raises."""

    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

    def flock(self, fd, flags: int) -> None:
        if flags & self.LOCK_UN:
            unlock_fd(fd)
            return
        try:
            lock_fd(fd, blocking=not flags & self.LOCK_NB, shared=bool(flags & self.LOCK_SH))
        except OSError as exc:
            if flags & self.LOCK_NB and exc.errno == errno.EACCES and not isinstance(exc, BlockingIOError):
                raise BlockingIOError(errno.EAGAIN, "lock held") from exc
            raise


FLOCK = _Flock() if fcntl is None else None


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
