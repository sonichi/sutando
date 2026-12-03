"""Prototype, off unless install wrote HOOK_FETCH=1: the Hatch hook fetches tasks itself.

Hatch reaps every process a tool run started some minutes after the run ends, so a Sparrow the
keepawake starts is down most of the time. The hook runs every few seconds, so before task_fields
lists the task dir it runs one bounded Sparrow pass (`REMOTE_TASK_ONCE_S`): poll once, write and
ack what is served, drain outbound once. That pass is Sparrow's own code, environment and locks:
a live bridge for this agent (this install or another) makes it stand down, and a bridge starting
while it runs waits for it to let go. The hook script itself is unchanged.

A bridge counts as serving only by a recent successful poll of its own, not by its process. One
that holds the lock without that is wedged, and the hook still never takes its lock: its heartbeat
runs off its poll loop, so it may be mid-poll. The keepawake stops a holder with no good poll for
keepalive.WEDGED_AFTER_S and proves it gone; the next hook pass then takes over. A refused token
is not retried every pass: only once the token file changes, or hourly (keepalive.token_retry_due).
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from . import liveness

HOOK_FETCH_KEY = "HOOK_FETCH"
# The pass's own budget: poll, acks and the outbound drain end inside it.
FETCH_BUDGET_S = 5.0
# Killed past this. The hook gives task_fields 12 s (`timeout -k 1 12`); the listing keeps the rest.
FETCH_HARD_S = 8.0
STAND_DOWN_EXIT = 75
POLL_FRESH_S = liveness.SERVING_FRESH_S
NONE, SERVING, WEDGED = liveness.NONE, liveness.SERVING, liveness.WEDGED
OFF, RAN, STOOD_DOWN, TIMED_OUT, FAILED, MISSING, TOKEN_REJECTED = (
    "off", "ran", "stood_down", "timed_out", "failed", "missing", "token_rejected")


def enabled(cfg: dict) -> bool:
    return (cfg.get(HOOK_FETCH_KEY) or "").strip() == "1"


def bridge_state(cfg: dict, now: "float | None" = None) -> str:
    """liveness.holder_state of this install's lock holder: NONE, SERVING or WEDGED."""
    return liveness.holder_state(liveness.snapshot(cfg), time.time() if now is None else now)


def fetch(cfg: dict, budget_s: float = FETCH_BUDGET_S, hard_s: float = FETCH_HARD_S,
          run=None) -> str:
    """One pass when enabled and no live Sparrow holds the lock; what happened, as one word."""
    if not enabled(cfg):
        return OFF
    holder = bridge_state(cfg)
    if holder != NONE:
        return holder
    from . import cli, keepalive
    if not liveness.token_retry_due(cfg, time.time()):
        return TOKEN_REJECTED
    exe = cli._find_console_script(cli.SPARROW_COMMAND)
    if not exe:
        return MISSING
    env = dict(keepalive.sparrow_environ(cfg), REMOTE_TASK_ONCE_S=f"{budget_s:g}")
    run = run or subprocess.run
    # Same process group as the hook's `timeout`, so its kill reaches this child too.
    try:
        r = run([exe], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=hard_s, check=False)
    except subprocess.TimeoutExpired:
        return TIMED_OUT
    except OSError:
        return FAILED
    if r.returncode == STAND_DOWN_EXIT:
        return STOOD_DOWN
    return RAN if r.returncode == 0 else FAILED


def maybe_fetch(gateway_instance: str = "") -> str:
    """For task_fields: the install the hook's GATEWAY_INSTANCE names (a named instance, or the
    primary that carries it) decides, with its own config and token file; never raises."""
    from . import cli
    try:
        name = (gateway_instance or "").strip()
        if name and cli.config_override_problem_for(name):
            os.environ.pop("SPARROW_HATCH_CONFIG", None)   # another install's, inherited from the shell
        name = cli.resolve_instance(name)
        if cli.instance_problem(name):
            return FAILED
        cli.set_instance(name)
        return fetch(cli._installed_config())
    except Exception:  # noqa: BLE001 — the listing runs whatever the fetch did
        return FAILED
