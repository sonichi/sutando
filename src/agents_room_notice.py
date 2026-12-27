#!/usr/bin/env python3
"""One plain line in the owner's agents room while sessions of this computer stand at Claude Code's account question unanswered.

Every session's input monitor (core-input-watch.py) calls `account_question` each tick, beside the card to the owner. They
share one record, changed under its lock: which sessions ask, and what was said. So a change of account that stops the
core and all its workers brings one line, and one when the last of them is through. Which room is `bridges.agents_room` in
sutando.config*.json (sutando_config.resolve_agents_room); empty means no line.

The record is written before a line, so a crash can lose one and never repeats it. A line has an end in its name, after
which no bridge posts it (proactive_routing.is_expired). One that no bridge took by then is withdrawn, and tried once more
when the bridge is back and the question still stands.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Optional

import result_publish
from file_lock import locked_file
from proactive_routing import expiring_filename, target_channel_kind
from sutando_config import resolve_agents_room

UNSENT_S = 15 * 60
# The first line waits this long, so that it can count the sessions that ask at the same time.
SETTLE_S = 60
SEEN_EVERY_S = 60
# A session whose monitor has not looked for this long is not counted as asking, but holds the end back until it is heard
# of again, or this much longer: nothing is known of it.
SEEN_MAX_S, LOST_MAX_S = 10 * 60, 6 * 3600
TRIES = 2
ASKED, OVER = "asked", "over"
RECORD = "agents-room-account.json"


def _whose(seats) -> "tuple[str, bool]":
    """(the sessions in words, whether they are several)."""
    workers = sum(1 for s in seats if s)
    core = "my core session" if "" in seats else ""
    if not workers:
        return core, False
    if not core:
        return ("one of my workers", False) if workers == 1 else (f"{workers} of my workers", True)
    return f"{core} and {workers} worker{'' if workers == 1 else 's'}", True


def asked_line(seats, since: float) -> str:
    whose, several = _whose(seats)
    at = time.localtime(since)
    return (f"Since {at.tm_hour % 12 or 12}:{at.tm_min:02d} {'AM' if at.tm_hour < 12 else 'PM'} on {time.strftime('%b', at)} "
            f"{at.tm_mday} Claude Code asks which account {whose} should go on with. I can't answer that, and "
            f"{'they take' if several else 'it takes'} no messages until it is answered. Only my owner can choose the account.")


OVER_LINE = "The question about the account is gone."


def _read(path: Path) -> dict:
    """The record; an empty one when there is none. One that is there and unreadable raises: what was said is unknown."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"seats": {}, "lost": {}, "line": {}}
    if not isinstance(data, dict) or not all(isinstance(data.get(k), dict) for k in ("seats", "lost", "line")):
        raise ValueError(f"{path.name} is not a record")
    return data


def _withdraw(results: Path, line: dict) -> bool:
    """Take a line back that no bridge has claimed; False when one has it, or had it."""
    try:
        (results / str(line.get("file") or "-")).unlink()
    except OSError:
        return False
    return True


def _next(rec: dict, results: Path, now: float, serving: bool, room: Optional[str], seen_gone: bool) -> "tuple[dict, str]":
    """(the record's `line` now, the text to publish under its file name or "")."""
    seats, line = rec["seats"], rec["line"]
    if line and now >= float(line.get("until") or 0):
        if line.get("said") == OVER:
            _withdraw(results, line)
            line = {}
        elif _withdraw(results, line):
            line = {**line, "file": ""}
    if not seats:
        if line.get("said") != ASKED or rec["lost"]:
            return line, ""
        # Nobody was told of the question, or no session was seen to get past it: then nothing is said of its end.
        if not line.get("file") or _withdraw(results, line) or not seen_gone:
            return {}, ""
        return _line(OVER, line["room"], now), OVER_LINE
    since = min(float(s.get("since") or now) for s in seats.values())
    again = line.get("said") == ASKED and not line.get("file") and line.get("room") and serving and line.get("tries", 1) < TRIES
    if (line.get("said") == ASKED and not again) or now - since < SETTLE_S:
        return line, ""
    room = resolve_agents_room() if room is None else room
    if not room:
        return line, ""
    _withdraw(results, line)            # an "over" nobody has taken is no longer true
    if target_channel_kind(room) is None:
        print("agents-room: bridges.agents_room names no room; no line about the account question", file=sys.stderr, flush=True)
        return {"said": ASKED, "file": "", "room": ""}, ""
    return {**_line(ASKED, room, now), "tries": line.get("tries", 1) + 1 if again else 1}, asked_line(seats, since)


def _line(said: str, room: str, now: float) -> dict:
    return {"said": said, "room": room, "until": now + UNSENT_S,
            "file": expiring_filename(f"agents-room-{int(now * 1000)}", now + UNSENT_S, target_channel_kind(room))}


def account_question(workspace, seat: str = "", asked: Optional[bool] = None, serving: bool = True,
                     now: Optional[float] = None, room: Optional[str] = None) -> None:
    """One tick of one session's monitor: `asked` True while the question stands there and is not being answered, False
    once it is gone, None when neither can be told. `serving`: whether the message bridge is up. Never raises: the
    monitor goes on without the line."""
    now, workspace = time.time() if now is None else now, Path(workspace)
    path, results = workspace / "state" / RECORD, workspace / "results"
    try:
        if not asked and not path.exists():
            return
        with locked_file(path.with_name(f".{RECORD}.lock"), timeout=2):
            rec = _read(path)
            before = json.dumps(rec)
            mine = rec["seats"].get(seat) or rec["lost"].get(seat)
            if asked:
                if seat not in rec["seats"] or now - float(mine.get("seen") or 0) >= SEEN_EVERY_S:
                    rec["seats"][seat] = {"since": (mine or {}).get("since", now), "seen": now}
                rec["lost"].pop(seat, None)
            elif asked is False:
                rec["seats"].pop(seat, None)
                rec["lost"].pop(seat, None)
            for s, v in list(rec["seats"].items()):
                if now - float(v.get("seen") or 0) >= SEEN_MAX_S:
                    rec["lost"][s] = rec["seats"].pop(s)
            for s, v in list(rec["lost"].items()):
                if now - float(v.get("seen") or 0) >= LOST_MAX_S:
                    del rec["lost"][s]
            rec["line"], text = _next(rec, results, now, serving, room, asked is False and mine is not None)
            if not any(rec.values()):
                path.unlink(missing_ok=True)
            elif json.dumps(rec) != before:
                result_publish.publish_text(path, json.dumps(rec))
            if text:
                result_publish.publish_text(results / rec["line"]["file"], f"[channel: {rec['line']['room']}]\n{text}\n")
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        why = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"agents-room: no line about the account question ({why})", file=sys.stderr, flush=True)
