"""Read a small regular file without ever blocking: the one reader for credential files and attachments.

A FIFO, device or directory named where a credential file is expected is refused before any read
(opened non-blocking, then fstat), and a file over the size bound is refused too, so startup can
never hang on a path someone pointed at the wrong thing. read_regular says why it refused, so a
caller can name the refusal instead of treating it as absence; `unreadable` tells a failed open or
read from a refusal of what the file is. With `follow=False` a symlink is refused, not followed;
read_private refuses one too, and a credential file that is not this user's alone.
Stdlib only; vendored byte-identical into the ag2-sparrow package by tools/sync_from_src.py.
"""
from __future__ import annotations

import errno
import os
import stat
from typing import Callable, Optional, Tuple

MAX_BYTES = 1 << 20
_ABSENT = (errno.ENOENT, errno.ENOTDIR)


def unreadable(reason: str) -> bool:
    """True for a refusal that says nothing about the file's content: its open or read failed."""
    return reason.startswith("unreadable")


def read_regular(path: str, limit: int = MAX_BYTES, dir_fd: Optional[int] = None,
                 follow: bool = True, private: bool = False) -> Tuple[Optional[str], str]:
    """(text, "") when `path` (relative to `dir_fd` when given) was read; (None, "") when it does
    not exist; (None, reason) when it exists but was refused: not a regular file, a symlink with
    `follow=False`, over `limit` bytes, unreadable or not UTF-8. `private` also refuses a symlink,
    a file another user owns, and any group or other permission bit."""
    data, reason = read_regular_bytes(path, limit, dir_fd, follow, private)
    if data is None:
        return None, reason
    try:
        return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"), ""
    except UnicodeDecodeError:
        return None, "not UTF-8"


def read_regular_bytes(path: str, limit: int = MAX_BYTES, dir_fd: Optional[int] = None,
                       follow: bool = True, private: bool = False,
                       verify: Optional[Callable[[os.stat_result], str]] = None) -> Tuple[Optional[bytes], str]:
    """read_regular's bytes, undecoded. `verify` judges the opened file's fstat before any read;
    a non-empty reason it returns refuses the file."""
    private = private and os.name == "posix"  # elsewhere st_mode and st_uid carry no ownership to check
    # Windows has no O_NONBLOCK or O_NOFOLLOW; its O_BINARY keeps the bytes as they are.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    if not follow or private:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    before = None
    try:
        if not follow and not hasattr(os, "O_NOFOLLOW"):
            before = os.lstat(path)
            if _is_link(before):
                return None, "a symlink"
        fd = os.open(path, flags, dir_fd=dir_fd)
    except OSError as e:
        if e.errno in _ABSENT:
            return None, ""
        if private and e.errno == errno.ELOOP:
            return None, "a symlink; a private credential file must be the file itself"
        if not follow and e.errno == errno.ELOOP:
            return None, "a symlink"
        return None, f"unreadable ({errno.errorcode.get(e.errno, 'error')})"
    except (ValueError, TypeError):
        return None, "not a usable path"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "not a regular file"
        if before is not None and not os.path.samestat(before, info):
            return None, "unreadable (replaced while it was opened)"
        if private and info.st_uid != os.geteuid():
            return None, f"owned by uid {info.st_uid}, not this user"
        if private and info.st_mode & 0o077:
            return None, f"mode {stat.S_IMODE(info.st_mode):04o}; a private credential file must be 0600"
        refused = verify(info) if verify is not None else ""
        if refused:
            return None, refused
        return read_fd_bytes(fd, limit, info)
    except OSError as e:
        return None, f"unreadable ({errno.errorcode.get(e.errno, 'error')})"
    finally:
        os.close(fd)


def _is_link(info: os.stat_result) -> bool:
    """A symlink, or another Windows reparse point such as a junction."""
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def read_fd_bytes(fd: int, limit: int, info: Optional[os.stat_result] = None) -> Tuple[Optional[bytes], str]:
    """At most `limit` bytes of an open regular file; refused when it is, or grows, over `limit`."""
    if (info if info is not None else os.fstat(fd)).st_size > limit:
        return None, f"over {limit} bytes"
    chunks, size = [], 0
    while size <= limit:
        chunk = os.read(fd, limit + 1 - size)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > limit:
        return None, f"over {limit} bytes"  # grew past the bound after the fstat
    return b"".join(chunks), ""


def read_private(path: str, limit: int = MAX_BYTES) -> Tuple[Optional[str], str]:
    """read_regular for a file that holds a credential by itself: this user's, mode 0600, no symlink."""
    return read_regular(path, limit, private=True)


def read_regular_text(path: str, limit: int = MAX_BYTES) -> Optional[str]:
    """`path`'s UTF-8 text, or None when it is missing or refused (read_regular says which)."""
    return read_regular(path, limit)[0]
