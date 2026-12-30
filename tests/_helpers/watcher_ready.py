"""For tests that start a real src/watch-tasks-stream.sh and are about what an event makes it do.

A file written before fswatch watches the folder raises no event, and a single later one can get lost too. The
watcher finds such a file by itself after a while, so a test that waits long enough passes without any event.
"""
from __future__ import annotations

import subprocess
import time

# For the watcher's environment: what it does without an event lies far beyond any wait here.
EVENTS_ONLY = {"SUTANDO_WATCHER_CATCHUP_SECONDS": "86400", "SUTANDO_HELD_RETRY_INTERVAL": "86400"}


def past_the_startup_sweep(proc, timeout: float = 60.0) -> None:
    """Returns once the watcher runs fswatch. It lists its inbox before that, so what is written now is not in the list.
    For any role but `session`, whose watcher sweeps later."""
    end = time.monotonic() + timeout
    while subprocess.run(["pgrep", "-P", str(proc.pid), "-x", "fswatch"], stdout=subprocess.DEVNULL).returncode:
        if time.monotonic() > end or proc.poll() is not None:
            raise SystemExit("the watcher never started fswatch")
        time.sleep(0.1)


def until_an_event_does(proc, act, seen, timeout: float = 60.0) -> bool:
    """Calls `act(1)`, `act(2)`, ... two seconds apart until `seen()` holds: one of their events was enough.

    With EVENTS_ONLY nothing else can bring that about. False when it never does; raises when the watcher ends."""
    end, n = time.monotonic() + timeout, 0
    while time.monotonic() < end:
        n += 1
        act(n)
        pause = time.monotonic() + 2
        while time.monotonic() < pause:
            if seen():
                return True
            if proc.poll() is not None:
                raise SystemExit(f"the watcher ended (exit {proc.returncode})")
            time.sleep(0.1)
    return False
