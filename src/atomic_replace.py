"""Atomic publication with bounded retries for Windows sharing violations."""
from __future__ import annotations

import os
import time
from pathlib import Path

_WINDOWS_REPLACE_ATTEMPTS = 50
_WINDOWS_REPLACE_DELAY_S = 0.01


def retry_denied(action, attempts: int = _WINDOWS_REPLACE_ATTEMPTS):
    """`action()`; on Windows it is tried again while another process has the file open."""
    for attempt in range(attempts):
        try:
            return action()
        except PermissionError:
            if os.name != "nt" or attempt + 1 == attempts:
                raise
            time.sleep(_WINDOWS_REPLACE_DELAY_S)


def _written_at(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def replace_snapshot(tmp: Path, target: Path, *, keep_newer: bool = False) -> bool:
    """Publish atomically, retrying transient Windows sharing violations. False only with
    `keep_newer`: a later snapshot landed during the wait, so nothing was written and `tmp` is still there."""
    before = _written_at(target) if keep_newer else 0

    def swap():
        if keep_newer and before != (now := _written_at(target)) and now > _written_at(tmp):
            return False
        os.replace(tmp, target)
        return True
    return retry_denied(swap)
