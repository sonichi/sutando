#!/usr/bin/env python3
"""One plain line in the owner's agents room while a session stands at Claude Code's account question unanswered.

The input monitor (core-input-watch.py) calls `account_question` each tick, beside the card to the owner. Which room is
`bridges.agents_room` in sutando.config*.json (sutando_config.resolve_agents_room); empty means no line. One line per
question and one when it is over, across monitor restarts: the seat's record says what was said and is written first,
so a crash can lose a line and never repeats one. A line no bridge has taken after UNSENT_S is withdrawn, and a question
nobody was told of gets no line at its end.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Optional

import result_publish
from proactive_routing import proactive_filename, target_channel_kind
from sutando_config import resolve_agents_room

UNSENT_S = 15 * 60
ASKED, OVER = "asked", "over"


def _whose(seat: str) -> str:
    return f"my worker {seat[:8]}" if seat else "my core session"


def asked_line(seat: str = "") -> str:
    return (f"Claude Code asks which account {_whose(seat)} should go on with, and I can't answer that myself. "
            "It takes no messages until somebody does. My owner can answer it on the card I sent or in the session's "
            "terminal; another agent of theirs on this computer can help with the terminal.")


def over_line(seat: str = "") -> str:
    return f"The question about the account is gone, and {_whose(seat)} takes messages again."


def record_path(workspace, seat: str = "") -> Path:
    tag = re.sub(r"[^A-Za-z0-9_-]", "-", seat)
    return Path(workspace) / "state" / f"agents-room-account{f'.{tag}' if tag else ''}.json"


def _read(path: Path) -> dict:
    """The record; {} when there is none. One that is there and unreadable raises: what was said is then unknown."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a record")
    return data


def _save(path: Path, **rec) -> None:
    result_publish.publish_text(path, json.dumps(rec))


def _say(workspace: Path, path: Path, said: str, room: str, text: str, now: float) -> None:
    name = proactive_filename(f"agents-room-{int(now * 1000)}", target_channel_kind(room))
    _save(path, said=said, file=name, at=now, room=room)
    result_publish.publish_text(workspace / "results" / name, f"[channel: {room}]\n{text}\n")


def _withdraw(workspace: Path, rec: dict) -> bool:
    """Take a line back that no bridge has claimed; False when one has it, or had it."""
    try:
        (workspace / "results" / str(rec.get("file") or "-")).unlink()
    except OSError:
        return False
    return True


def account_question(workspace, seat: str = "", asked: Optional[bool] = None, now: Optional[float] = None,
                     room: Optional[str] = None) -> None:
    """One tick: `asked` True while the question stands and is not being answered, False once the session has moved on,
    None when neither can be told. Never raises: the monitor goes on without the line."""
    now, workspace = time.time() if now is None else now, Path(workspace)
    path = record_path(workspace, seat)
    try:
        rec = _read(path)
        if rec and now - float(rec.get("at") or 0) >= UNSENT_S and _withdraw(workspace, rec):
            rec["file"] = ""
            _save(path, **rec)
        if asked and rec.get("said") != ASKED:
            room = resolve_agents_room() if room is None else room
            if not room:
                return
            _withdraw(workspace, rec)           # an "over" nobody has taken is no longer true
            if target_channel_kind(room) is None:
                _save(path, said=ASKED, file="", at=now, room="")
                raise ValueError("bridges.agents_room names no room")
            _say(workspace, path, ASKED, room, asked_line(seat), now)
        elif asked is False and rec.get("said") == ASKED:
            if rec.get("file") and not _withdraw(workspace, rec):
                _say(workspace, path, OVER, str(rec.get("room") or ""), over_line(seat), now)
            else:
                path.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError) as exc:
        why = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"agents-room: no line about the account question ({why})", file=sys.stderr, flush=True)
