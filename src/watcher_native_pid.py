"""Bind a Windows watcher's native process identity to its Bash sentinel."""
from __future__ import annotations

import os
import re
import socket
import sys
from pathlib import Path

import outbox
import util_paths
from file_lock import locked_file
from outbox import OwnerState
from private_file import replace_text


def _line(path: Path, instance: str, shell: str, pid: int, start: int) -> str:
    stat = path.stat()
    host = socket.gethostname()
    if not instance or not host or not stat.st_ino or not shell.isdecimal() or int(shell) <= 0:
        raise ValueError("unverifiable watcher stamp")
    if not 0 < pid <= 0xFFFFFFFF or start <= 0 or path.read_text(encoding="ascii") != shell + "\n":
        raise ValueError("invalid watcher identity")
    return (f"v1\t{host}\t{stat.st_dev}\t{stat.st_ino}\t{stat.st_mtime_ns}"
            f"\t{instance}\t{shell}\t{pid}\t{start}\n")


def _guard(path: Path):
    return locked_file(path.with_suffix(".pid.win32.lock"), timeout=0.5)


def _verified(path: Path, record: Path):
    line = record.read_text(encoding="utf-8")
    _, instance, shell, pid_text, start_text = line.rsplit("\t", 4)
    pid, start = int(pid_text), int(start_text)
    if line != _line(path, instance, shell, pid, start):
        raise ValueError("stale watcher record")
    return instance, (line, pid, start)


def main(argv) -> int:
    if os.name != "nt" or len(argv) != 3:
        return 1
    try:
        if argv[0] == "--retire":
            path, claim = map(Path, argv[1:])
            with _guard(path):
                record = path.with_suffix(".pid.win32")
                _verified(claim, record)
                record.unlink()
            return 0

        sentinel, shell, native = argv
        if not native.isascii() or not native.isdigit():
            return 1
        owner = outbox.process_identity(int(native))
        identity = util_paths._runtime_identity()
        if owner.state != OwnerState.ALIVE or not owner.start_usec or identity is None:
            return 1
        runtime, keys = identity
        instance = keys.encode_part(runtime.instance_id())
        path = Path(sentinel)
        with _guard(path):
            line = _line(path, instance, shell, owner.pid, owner.start_usec)
            replace_text(path.with_suffix(".pid.win32"), line)
        return 0
    except (ValueError, OSError):
        return 1


def _snapshot(state: Path, worker_id: str, keys) -> dict:
    prefix = util_paths.WATCHER_SENTINEL_STEM + "-"
    target = keys.encode_part(worker_id)
    found = {}
    for entry in state.iterdir():
        if not entry.name.startswith(prefix):
            continue
        match = re.fullmatch(r"(.+\.pid)(\.win32|\.claim\.\d+)?", entry.name)
        if not match:
            continue
        path = entry.with_name(match[1])
        key = path.stem[len(prefix):]
        bounded = keys.TRUNC in key
        if not bounded and keys.decode_key(key)[1] != worker_id:
            if key == target:
                raise ValueError("unscoped watcher")
            continue
        # A cleanup claim may still be restored to its original name.
        if match[2] and match[2] != ".win32":
            raise ValueError("watcher cleanup in progress")
        if path in found:
            continue
        record = path.with_suffix(".pid.win32")
        record.stat()  # Avoid creating locks for legacy sentinels.
        with _guard(path):
            instance, stamp = _verified(path, record)
        if instance == target:
            found[path] = stamp
        elif not bounded:
            raise ValueError("inconsistent watcher instance")
    return found


def worker_state(state: Path, worker_id: str) -> OwnerState:
    identity = util_paths._runtime_identity()
    if identity is None:
        return OwnerState.UNKNOWN
    try:
        records = _snapshot(state, worker_id, identity[1])
        for _, pid, start in records.values():
            owner = outbox.process_identity(pid)
            if owner.state == OwnerState.DEAD:
                continue
            if owner.state == OwnerState.ALIVE and owner.start_usec == start:
                return OwnerState.ALIVE
            return OwnerState.UNKNOWN
        # A new or replaced watcher invalidates the exit observations.
        if records and records == _snapshot(state, worker_id, identity[1]):
            return OwnerState.DEAD
    except (OSError, ValueError):
        pass
    return OwnerState.UNKNOWN


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
