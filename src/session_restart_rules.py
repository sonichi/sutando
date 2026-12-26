#!/usr/bin/env python3
"""One set of rules for when an agent's stopped session may start again. It answers, and starts nothing.

Every keeper of a session (a standalone agent's, the cloud's) asks here, so waits, the hourly
limit and the usage limit are the same everywhere. The answer is one of:

    start   start the session now
    wait    not yet: `until` is the time of the next try (null while there is no internet)
    stop    someone meant it to stop: start nothing

Rules: the first restart after a crash is at once; each later one in a row waits 30 s, doubling to
at most 15 min; a run of 10 min ends the row. At most 6 starts in any 60 min. No start without
internet, or while the provider's usage limit holds (`core_limit_hold`, which sends its own notice).
A start someone asked for clears all of it and is not counted.

`tell` in an answer is a notice the owner has not had yet; after sending it the keeper calls
`told`, so each is sent once per incident. The record is `state/session-restarts/<seat>.json`,
on disk so it survives the keeper; this module is its only writer.

    session_restart_rules.py SEAT ask [--offline]     exit 0: start, 75: wait or stop
    session_restart_rules.py SEAT started [--wanted]  a session was started
    session_restart_rules.py SEAT alive               the session is alive (call on every check)
    session_restart_rules.py SEAT ended               the session is gone, however it ended
    session_restart_rules.py SEAT stopped             someone meant it to stop
    session_restart_rules.py SEAT told offline|hourly the owner has had that notice
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core_limit_hold  # noqa: E402

FIRST_WAIT_S = 30.0
MAX_WAIT_S = 900.0
HEALTHY_S = 600.0
MAX_STARTS = 6
WINDOW_S = 3600.0
START, WAIT, STOP = "start", "wait", "stop"
NOTICES = ("offline", "hourly")
EX_TEMPFAIL = 75
_SEAT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def record_path(workspace, seat: str) -> Path:
    if not _SEAT.fullmatch(seat or ""):
        raise ValueError("a seat name is 1 to 64 letters, digits, dots, dashes or underscores")
    return Path(workspace) / "state" / "session-restarts" / f"{seat}.json"


def _number(value) -> Optional[float]:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if ok else None


def _clean(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    starts = raw.get("starts") if isinstance(raw.get("starts"), list) else []
    told = raw.get("told") if isinstance(raw.get("told"), list) else []
    return {
        "failures": max(0, min(1000, int(_number(raw.get("failures")) or 0))),
        "starts": sorted(s for s in map(_number, starts) if s is not None),
        "running_since": _number(raw.get("running_since")),
        "ended_at": _number(raw.get("ended_at")),
        "stopped": raw.get("stopped") is True,
        "told": [n for n in NOTICES if n in told],
    }


def read(workspace, seat: str) -> dict:
    """The seat's record; an absent or damaged one reads as a session that never crashed."""
    try:
        return _clean(json.loads(record_path(workspace, seat).read_text()))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return _clean(None)


@contextlib.contextmanager
def _update(workspace, seat: str):
    """The record under its lock, written back atomically when it changed."""
    path = record_path(workspace, seat)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = read(workspace, seat)
        before = json.dumps(record)
        yield record
        if json.dumps(record) == before:
            return
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{seat}.")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(record, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


def _recent(starts: list, now: float) -> list:
    return [s for s in starts if 0 <= now - s < WINDOW_S]


def wait_after(failures: int) -> float:
    """How long to wait after the last of `failures` crashes in a row."""
    return 0.0 if failures < 2 else min(FIRST_WAIT_S * 2 ** min(failures - 2, 16), MAX_WAIT_S)


def decide(record: dict, now: float, *, online: bool = True, hold: Optional[dict] = None) -> dict:
    """The answer for this moment. Pure: the record, the clock, the network and the hold are passed in."""
    def answer(action, reason, until=None, notice=None):
        return {"action": action, "until": until, "reason": reason,
                "tell": notice if notice and notice not in record["told"] else None}

    if record["stopped"]:
        return answer(STOP, "it was stopped on purpose")
    if not online:
        return answer(WAIT, "there is no internet", notice="offline")
    waits = []
    until = _number((hold or {}).get("until"))
    if until is not None:
        waits.append((until, "the usage limit is reached", None))
    recent = _recent(record["starts"], now)
    if len(recent) >= MAX_STARTS:
        waits.append((recent[-MAX_STARTS] + WINDOW_S,
                      f"it was started {len(recent)} times in the last hour", "hourly"))
    ended = record["ended_at"]
    # An end in the future means the clock was set back: waiting for it could take days.
    if ended is not None and ended <= now:
        waits.append((ended + wait_after(record["failures"]),
                      f"it stopped {record['failures']} times in a row", None))
    waits = [w for w in waits if w[0] > now]
    if not waits:
        return answer(START, "nothing holds it back")
    until, reason, notice = max(waits, key=lambda w: w[0])
    return answer(WAIT, reason, until, notice)


def ask(workspace, seat: str, now: Optional[float] = None, *, online: bool = True,
        hold_seat: Optional[str] = None) -> dict:
    """`decide` on the seat's record and the usage-limit hold that applies to it. Writes nothing."""
    at = time.time() if now is None else now
    if hold_seat:
        hold = core_limit_hold.active_hold(Path(workspace), at, hold_seat)
    else:
        hold = core_limit_hold.binding_hold(Path(workspace), at)
    return decide(read(workspace, seat), at, online=online, hold=hold)


def started(workspace, seat: str, now: Optional[float] = None, *, wanted: bool = False) -> None:
    at = time.time() if now is None else now
    with _update(workspace, seat) as r:
        if wanted:
            r.update(_clean(None))
        else:
            # Two writers may report out of order, so a slightly later start is kept too.
            near = [s for s in r["starts"] if abs(at - s) < WINDOW_S]
            r["starts"] = sorted(near + [at])[-2 * MAX_STARTS:]
            r["told"] = [n for n in r["told"] if n != "offline"]
        r.update(running_since=at, ended_at=None, stopped=False)


def alive(workspace, seat: str, now: Optional[float] = None) -> None:
    """Seen alive. After HEALTHY_S of it the row of crashes is over, noted while it still runs so
    that a keeper which misses the end does not mistake the gap for a healthy run."""
    at = time.time() if now is None else now
    with _update(workspace, seat) as r:
        if r["stopped"]:
            return  # still shutting down: only a new start takes back a meant stop
        if r["running_since"] is None or r["running_since"] > at:
            r.update(running_since=at, ended_at=None)
        elif at - r["running_since"] >= HEALTHY_S:
            r.update(failures=0, told=[])


def ended(workspace, seat: str, now: Optional[float] = None) -> None:
    """The session is gone. Counted once however often it is reported, and not after a meant stop."""
    at = time.time() if now is None else now
    with _update(workspace, seat) as r:
        if r["running_since"] is None:
            return
        r.update(failures=r["failures"] + 1, running_since=None, ended_at=at)


def stopped(workspace, seat: str) -> None:
    with _update(workspace, seat) as r:
        r.update(_clean(None))
        r["stopped"] = True


def told(workspace, seat: str, notice: str) -> None:
    if notice not in NOTICES:
        raise ValueError(f"unknown notice {notice!r}")
    with _update(workspace, seat) as r:
        r["told"] = [n for n in NOTICES if n in r["told"] or n == notice]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="When may a stopped agent session start again?")
    ap.add_argument("seat")
    ap.add_argument("event", choices=("ask", "started", "alive", "ended", "stopped", "told"))
    ap.add_argument("notice", nargs="?", choices=NOTICES)
    ap.add_argument("--offline", action="store_true", help="ask: there is no internet")
    ap.add_argument("--wanted", action="store_true", help="started: someone asked for this start")
    ap.add_argument("--hold-seat", help="ask: read this worker seat's usage-limit hold, not the core's")
    ap.add_argument("--workspace")
    a = ap.parse_args(argv)
    if (a.event == "told") != bool(a.notice):
        ap.error("told needs a notice, and nothing else takes one")
    if a.workspace:
        ws = Path(a.workspace)
    else:
        from workspace_default import resolve_workspace
        ws = Path(resolve_workspace())
    if a.event == "ask":
        got = ask(ws, a.seat, online=not a.offline, hold_seat=a.hold_seat)
        print(json.dumps(got))
        return 0 if got["action"] == START else EX_TEMPFAIL
    if a.event == "started":
        started(ws, a.seat, wanted=a.wanted)
    elif a.event == "told":
        told(ws, a.seat, a.notice)
    else:
        {"alive": alive, "ended": ended, "stopped": stopped}[a.event](ws, a.seat)
    return 0


if __name__ == "__main__":
    sys.exit(main())
