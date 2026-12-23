"""Advisory Linux result wakeups. The outbound worker still owns every scan."""
import ctypes
import os
import select
import struct


# linux/inotify.h: each complete record includes its padded name length.
_EVENT = struct.Struct("=iIII")
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_TO = 0x00000080
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_UNMOUNT = 0x00002000
_IN_Q_OVERFLOW = 0x00004000
_IN_IGNORED = 0x00008000
_IN_ONLYDIR = 0x01000000
_IN_ISDIR = 0x40000000
_PUBLISH = _IN_CLOSE_WRITE | _IN_MOVED_TO
_GONE = _IN_DELETE_SELF | _IN_MOVE_SELF


def _check(value):
    if value < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return value


def _batch(data):
    """Coalesce one read into (wake, rebuild). Overflow can hide a lost watch."""
    ready = False
    offset = 0
    while offset < len(data):
        _, mask, _, size = _EVENT.unpack_from(data, offset)
        offset += _EVENT.size
        if mask & (_GONE | _IN_UNMOUNT | _IN_Q_OVERFLOW | _IN_IGNORED):
            return True, True
        if mask & _PUBLISH and not mask & _IN_ISDIR:
            name = data[offset:offset + size].rstrip(b"\0")
            # Legacy broker IDs need not carry the task- prefix.
            if name.endswith(b".txt") and not name.startswith(b"."):
                ready = True
        offset += size
    return ready, False


def watch(directory, stop, wake):
    """Return on shutdown or invalidation. The bridge backs off and re-registers."""
    libc = ctypes.CDLL(None, use_errno=True)
    init = libc.inotify_init1
    init.argtypes = [ctypes.c_int]
    add = libc.inotify_add_watch
    add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    fd = _check(init(os.O_NONBLOCK | os.O_CLOEXEC))
    try:
        _check(add(fd, os.fsencode(directory), _PUBLISH | _GONE | _IN_ONLYDIR))
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        wake()  # Sweep publications preceding registration, including during a rebuild.
        while not stop.is_set():
            if not poll.poll(500):
                continue
            try:
                data = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not data:
                return
            ready, rebuild = _batch(data)
            if ready:
                wake()
            if rebuild:
                return
    finally:
        os.close(fd)
