"""Exit contract for a channel bridge that is alive but has stayed unhealthy.

A bridge whose provider connection is wedged keeps running while receiving
nothing, and channel-bridge-wrapper.sh restarts a child only when it exits. This
module is the one owner of the "unhealthy for too long, exit so the supervisor
restarts it" decision; the wrapper treats EXIT_UNHEALTHY as a restart with its
own notice, and out-of-process watchdogs defer to it. The exit is armed only in
a child the wrapper marks as supervised: a bare launch has nothing to restart it.
"""
from __future__ import annotations

import math
import os
import sys
import time
from typing import Callable, Optional

# 76 == sysexits EX_PROTOCOL. Mirrored as a literal in channel-bridge-wrapper.sh.
EXIT_UNHEALTHY = 76

DEFAULT_EXIT_AFTER_S = 300.0
# Shorter windows clamp up: a typo like 1 must not turn every blip into a restart.
MIN_EXIT_AFTER_S = 60.0
# A gap this long between samples means the host slept; that time is not unhealthy time.
MAX_TICK_GAP_S = 60.0
# Set to "1" by channel-bridge-wrapper.sh in the child it supervises.
SUPERVISED_ENV = "SUTANDO_BRIDGE_SUPERVISED"
# A process never healthy since start waits this many windows: a restart
# rarely fixes an outage that predates it, so it must not loop at the window.
NEVER_HEALTHY_FACTOR = 6


def take_supervised(env: Optional[dict] = None) -> bool:
    """True when the wrapper launched this process; removes the flag so children do not inherit it."""
    env = os.environ if env is None else env
    return env.pop(SUPERVISED_ENV, None) == "1"


def config_key(channel: str) -> str:
    return f"{channel.upper()}_UNHEALTHY_EXIT_SEC"


def exit_after_s(channel: str, get: Optional[Callable[[str, str], Optional[str]]] = None) -> float:
    """Configured window in seconds; 0 disables, under 60 clamps to 60.

    An unreadable, negative or non-finite value is the default.
    """
    if get is None:
        from sutando_config import config_get as get
    raw = get(config_key(channel), str(int(DEFAULT_EXIT_AFTER_S)))
    try:
        value = float(raw) if raw is not None else DEFAULT_EXIT_AFTER_S
    except (TypeError, ValueError):
        return DEFAULT_EXIT_AFTER_S
    if not math.isfinite(value) or value < 0:
        return DEFAULT_EXIT_AFTER_S
    if value == 0:
        return 0.0
    return max(value, MIN_EXIT_AFTER_S)


class UnhealthyStreak:
    """Tracks one continuous unhealthy run; `observe` says when it is due to exit."""

    def __init__(self, exit_after: float):
        self.exit_after = exit_after
        self.since: Optional[float] = None
        self.last_tick: Optional[float] = None
        self.seen_healthy = False

    def window(self) -> float:
        return self.exit_after if self.seen_healthy else self.exit_after * NEVER_HEALTHY_FACTOR

    def observe(self, healthy: bool, now: Optional[float] = None) -> bool:
        if now is None:
            now = time.time()
        slept = self.last_tick is not None and now - self.last_tick > MAX_TICK_GAP_S
        self.last_tick = now
        if healthy:
            self.seen_healthy = True
            self.since = None
            return False
        if self.exit_after <= 0:
            return False
        if self.since is None or now < self.since or slept:
            self.since = now
            return False
        return now - self.since >= self.window()

    def unhealthy_for(self, now: Optional[float] = None) -> float:
        if self.since is None:
            return 0.0
        return max(0.0, (time.time() if now is None else now) - self.since)


def exit_unhealthy(channel: str, unhealthy_for_s: float, reason: str,
                   _exit: Callable[[int], None] = os._exit) -> None:
    """Log one line, then end the whole process (not just the calling thread)."""
    print(f"[{channel}-bridge] unhealthy for {int(unhealthy_for_s)}s ({reason}); "
          f"exiting {EXIT_UNHEALTHY} so the supervisor restarts it",
          file=sys.stderr, flush=True)
    sys.stdout.flush()
    _exit(EXIT_UNHEALTHY)
