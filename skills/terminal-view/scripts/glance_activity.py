"""Read a pinned Sparrow session's status. A snapshot never carries an actionable question."""
from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import skill_config

MANIFEST = Path(__file__).resolve().parents[1] / "manifest.json"
ENGINES = {"claude-code": ("claude", "claude_registration"), "codex": ("codex", "codex_app_server")}
LIMIT_S = 1.5


def _inventory(cwd: str) -> list:
    # Resolve before changing directories. No command, arguments or credential comes from a terminal.
    binary = shutil.which("sparrow")
    if not binary or not os.path.isabs(binary):
        return []
    deadline = time.monotonic() + LIMIT_S

    def read(*args):
        proc = subprocess.run([binary, *args], cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=max(0, deadline - time.monotonic()), check=True)
        return json.loads(proc.stdout)

    try:
        # Without discovery a CLI in the wrong directory can return a manually attached global pair.
        status = read("discovery", "status")
        if not isinstance(status, dict) or status.get("enabled") is not True:
            return []
        data = read("--agent", "glance", "list_agents")
        if isinstance(data, dict) and isinstance(data.get("sessions"), list):
            return data["sessions"]
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        pass
    return []


def _state(rows, kind, ident):
    engine, source = ENGINES[kind]
    matches = [row for row in rows if isinstance(row, dict) and row.get("agent") == engine
               and row.get("id") == ident]
    if len(matches) != 1 or matches[0].get("registration") not in ("observed", "registered"):
        return None
    activity = matches[0].get("activity")
    if not isinstance(activity, dict) or activity.get("source") != source:
        return None
    state, why = activity.get("state"), activity.get("kind")
    if state == "blocked" and why in ("permission", "question"):
        return "needs_you", why
    if state in ("working", "idle") and why is None:
        return ("ready" if state == "idle" else "working"), None
    return None


def _bindings(seats):
    try:
        pins = json.loads(skill_config.config_value("TERMINAL_VIEW_SPARROW", MANIFEST) or "{}")
    except (ValueError, RecursionError):
        return {}
    found = {}
    for seat in seats:
        if seat.record is not None or seat.kind not in ENGINES or not isinstance(pins, dict):
            continue
        pin = pins.get(seat.session.name)
        if not isinstance(pin, dict) or type(pin.get("pid")) is not int or pin["pid"] != seat.pid:
            continue
        cwd, ident = pin.get("cwd"), pin.get("id")
        if isinstance(cwd, str) and os.path.isabs(cwd) and isinstance(ident, str) and ident:
            found[seat.source] = (cwd, ident)
    return found


class Activity:
    def __init__(self):
        self._previous = {}

    def sample(self, seats):
        pins = _bindings(seats)
        if not pins:
            self._previous.clear()
            return {}
        # Share one inventory per project. A slow CLI must not stall subsequent batches.
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        try:
            jobs = {pool.submit(_inventory, path): path for path in {cwd for cwd, _ in pins.values()}}
            done, late = concurrent.futures.wait(jobs, timeout=LIMIT_S + 0.2)
            for job in late:
                job.cancel()
            snapshots = {jobs[job]: job.result() for job in done}
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        still = _bindings(seats)
        now, previous = int(time.time()), self._previous
        self._previous = {}
        result = {}
        for seat in seats:
            pin = pins.get(seat.source)
            if not pin or still.get(seat.source) != pin:
                continue
            state = _state(snapshots.get(pin[0], ()), seat.kind, pin[1])
            if state:
                key = (seat.source, pin, state)
                since = self._previous[key] = previous.get(key, now)
                result[seat.source] = dict(state=state[0], why=state[1], since=since)
        return result
