"""What Windows records about a process, read through the system's own calls.

The POSIX code asks `ps` for these. Importable everywhere; every function answers None off Windows.
Stdlib only.
"""

from __future__ import annotations

import os
from typing import Optional

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_COMMAND_LINE = 60  # the information class that answers with the command line


def _process_list():
    """(rows, whole): `(pid, parent's pid, start in microseconds since 1970)` of every process from the
    system's own list, which also names those this user may not open. `whole` is False when it was cut
    short; rows is None when it cannot be read."""
    if os.name != "nt":
        return None, False
    import ctypes

    class Info(ctypes.Structure):  # SYSTEM_PROCESS_INFORMATION, up to the parent's process id
        _fields_ = [("next", ctypes.c_uint32), ("threads", ctypes.c_uint32), ("reserved", ctypes.c_int64 * 3),
                    ("created", ctypes.c_int64), ("user", ctypes.c_int64), ("kernel", ctypes.c_int64),
                    ("name_len", ctypes.c_ushort), ("name_max", ctypes.c_ushort), ("name", ctypes.c_void_p),
                    ("priority", ctypes.c_int32), ("pid", ctypes.c_void_p), ("parent", ctypes.c_void_p)]

    try:
        query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
        query.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
        query.restype = ctypes.c_ulong
    except (OSError, AttributeError):
        return None, False
    size = ctypes.c_ulong(1 << 20)
    for _ in range(6):
        buf = ctypes.create_string_buffer(size.value)
        status = query(5, buf, size.value, ctypes.byref(size))
        if status != 0xC0000004:  # not "buffer too small"
            break
        size.value += 1 << 16
    if status != 0:
        return None, False
    rows, at, end = [], 0, min(size.value, len(buf))  # the system's own count: past it the buffer is only zeros
    while at + ctypes.sizeof(Info) <= end:
        info = Info.from_buffer(buf, at)
        rows.append((info.pid or 0, info.parent or 0, (info.created - 116444736000000000) // 10))
        if not info.next:
            return rows, True
        at += info.next
    return rows, False


def processes():
    """Every process as `(pid, parent's pid, start in microseconds since 1970)`; None when the list
    cannot be read whole. A parent may have ended, and its pid may be another program's by now."""
    rows, whole = _process_list()
    return rows if whole else None


def creation_usec(pid: int):
    """(listed, start in microseconds since 1970) of `pid` from the system's own process list, which
    names every process, also one this user may not open; (None, None) when the list cannot be read."""
    if os.name != "nt" or not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= 0xFFFFFFFF:
        return None, None
    rows, whole = _process_list()
    for found, _, start in rows or ():
        if found == pid:
            return True, start
    return (False, None) if whole else (None, None)


def command_line(pid) -> Optional[str]:
    """The command line the running process `pid` was started with; None when it cannot be read."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if os.name != "nt" or not 0 < pid <= 0xFFFFFFFF:
        return None
    import ctypes
    from ctypes import wintypes

    class Text(ctypes.Structure):  # UNICODE_STRING
        _fields_ = [("length", ctypes.c_ushort), ("maximum", ctypes.c_ushort), ("at", ctypes.c_void_p)]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        query = ctypes.WinDLL("ntdll").NtQueryInformationProcess
    except (OSError, AttributeError):
        return None
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    query.argtypes = [wintypes.HANDLE, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                      ctypes.POINTER(ctypes.c_ulong)]
    query.restype = ctypes.c_ulong
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = ctypes.c_ulong(0)
        query(handle, _PROCESS_COMMAND_LINE, None, 0, ctypes.byref(size))
        if not size.value:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if query(handle, _PROCESS_COMMAND_LINE, buf, size.value, ctypes.byref(size)) != 0:
            return None
        text = Text.from_buffer(buf)
        return ctypes.wstring_at(text.at, text.length // 2) if text.at else None
    finally:
        k32.CloseHandle(handle)


def split_command_line(line: str) -> Optional["list[str]"]:
    """`line` split into arguments by the system's own rule; None off Windows or when it refuses."""
    if os.name != "nt" or not isinstance(line, str) or not line.strip():
        return None
    import ctypes
    from ctypes import wintypes

    try:
        split = ctypes.WinDLL("shell32", use_last_error=True).CommandLineToArgvW
        free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    except (OSError, AttributeError):
        return None
    split.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    split.restype = ctypes.POINTER(wintypes.LPWSTR)
    free.argtypes = [ctypes.c_void_p]
    count = ctypes.c_int(0)
    parts = split(line, ctypes.byref(count))
    if not parts:
        return None
    try:
        return [parts[i] for i in range(count.value)]
    finally:
        free(parts)


def argv_vector(pid) -> Optional["list[str]"]:
    """The arguments of the running process `pid`, as Windows itself splits its command line."""
    line = command_line(pid)
    return split_command_line(line) if line else None
