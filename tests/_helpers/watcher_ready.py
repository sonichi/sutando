"""Waits until a started src/watch-tasks-stream.sh is ready: it has seen an event of its own come back.

A running fswatch isn't enough. A file written before it watches the folder raises no event, and on a busy
machine the watcher itself may need up to its ready timeout before it handles the first task.
"""
from __future__ import annotations

import time
from pathlib import Path

# For the watcher's environment: a busy machine gets this long, not the 10 s of a live core.
READY_ENV = {"SUTANDO_WATCHER_READY_TIMEOUT": "60"}


def wait_until_ready(proc, state_dir: "Path | str", timeout: float = 90.0) -> None:
    """Returns once the watcher `proc` has put its pid into its sentinel; raises when it ends or never does."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for sentinel in Path(state_dir).glob("watch*.pid"):
            try:
                if sentinel.read_text().strip() == str(proc.pid):
                    return
            except OSError:
                continue
        if proc.poll() is not None:
            raise SystemExit(f"the watcher ended (exit {proc.returncode}) before it was ready")
        time.sleep(0.1)
    raise SystemExit(f"the watcher was not ready within {timeout:.0f} s")
