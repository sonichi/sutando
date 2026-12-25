"""What becomes of a chat message that did not go out whole: the one rule for the Slack, Telegram and Discord bridges.

A bridge says how many parts a person can already see and what went wrong; `fate` says what that means:

- PARTLY: some of it is in the chat. It is never sent again from its start.
- UNCONFIRMED: it may have arrived (a timeout, a server error). It is never sent again either.
- NO_CONNECTION: it surely never left. It is tried again for up to a day.
- REFUSED: the server said no. It is tried again for ten minutes.

The time is the time spent trying (`Tries`): asleep, or with the bridge off, no time passes. It holds for own messages
on all three, for the answers of Slack and Telegram, and for the voice and phone answers Discord forwards. Discord sends
its own answers once.

A message that is not sent again is kept in `results/undelivered/`, which the health check lists, and one line says so.
That line is a file of its own, so it waits while there is no connection. It is a message like any other, except that
nothing is ever said about it: it can't lead to a second line.

A bridge that ends in the middle of a send cannot say what became of it. Then the mark of `proactive_recovery` counts,
which is written before the send: the message is UNCONFIRMED.
"""
from __future__ import annotations

import errno
import json
import math
import os
import re
import shutil
import socket
import time
import urllib.error
from enum import Enum
from pathlib import Path
from typing import Optional

import proactive_recovery
import undelivered_quarantine
from proactive_routing import proactive_filename
from tried_time import counted_gap

# Pauses of at most five minutes: a person may be waiting at a laptop that has just come back online.
RETRY_FOR_S = 24 * 3600.0
RETRY_PAUSE_MAX_S = 300.0
REFUSED_FOR_S = 600.0
PACE_MAX_S = 60.0


class Fate(str, Enum):
    PARTLY = "partly"
    UNCONFIRMED = "unconfirmed"
    NO_CONNECTION = "no connection"
    REFUSED = "refused"


SAID = {
    Fate.PARTLY: "Part of my last message couldn't be sent. I still have the text, so ask me if you want it.",
    Fate.UNCONFIRMED: "I couldn't confirm that my last message arrived. If you don't see it, ask me for it again.",
}

_NO_ROUTE = frozenset({errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN})


def given_up(bridge: str) -> str:
    """The line to the owner about a message that could not be delivered at all."""
    return f"I couldn't deliver one of my messages in {bridge.capitalize()}. I still have the text, so ask me if you want it."


def never_connected(error: Optional[BaseException]) -> bool:
    """Whether no connection was made, so nothing can have arrived. A timeout is not one: it may come after the send."""
    for _ in range(4):
        if isinstance(error, socket.gaierror) or (isinstance(error, OSError) and error.errno in _NO_ROUTE):
            return True
        error = getattr(error, "reason", None)
        if not isinstance(error, BaseException):
            return False
    return False


def fate(shown: int, error: Optional[BaseException] = None) -> Fate:
    """What a send that did not succeed means: `shown` parts are in the chat, and `error` broke it, None when the
    server answered with a refusal."""
    if shown > 0:
        return Fate.PARTLY
    if error is None:
        return Fate.REFUSED
    if isinstance(error, urllib.error.HTTPError):
        return Fate.REFUSED if 400 <= error.code < 500 and error.code != 408 else Fate.UNCONFIRMED
    return Fate.NO_CONNECTION if never_connected(error) else Fate.UNCONFIRMED


def may_try_again(what: Fate) -> bool:
    return what in (Fate.NO_CONNECTION, Fate.REFUSED)


def _identity(path: Path) -> Optional[list]:
    """Tells this message from a later one of the same name; it stays through a claim and its release."""
    try:
        found = os.stat(path)
        return [found.st_ino, found.st_mtime_ns]
    except OSError:
        return None


def outranks(before: Optional[BaseException], error: Optional[BaseException], fate_of=None) -> Optional[BaseException]:
    """Which of two errors of one message counts: the first, unless a later one leaves open whether it arrived."""
    fate_of = fate_of or (lambda e: fate(0, e))
    return error if before is None or (error is not None and fate_of(error) is Fate.UNCONFIRMED) else before


class Tries:
    """How long a bridge has tried to send each message: the time from one failed try to the next, added up, each gap
    as `tried_time.counted_gap` has it, and when it is tried again: after 1 second, then 2, 4 ... up to a minute.

    Kept beside the message, so a bridge that restarts goes on where it was. While that cannot be written it is kept
    in memory, and the message's own age ends it: after a day, asleep or not, so that restarts cannot go on for ever."""

    def __init__(self):
        self._tried: dict = {}

    def _so_far(self, path: Path) -> dict:
        """What is known of this message: `last` failed try, `due` for the next, how many (`n`), and the seconds
        `spent` for each reason; {} for one that was not tried, or whose record says nothing."""
        note = proactive_recovery.note_beside(path, ".tried")
        known = self._tried.get(str(note)) or proactive_recovery.read_note(note)
        spent = known.get("spent")
        numbers = [known.get("last"), known.get("due"), known.get("n"), *(spent.values() if isinstance(spent, dict) else [None])]
        if known.get("of") != _identity(path) or not all(
                isinstance(n, (int, float)) and math.isfinite(n) and n >= 0 for n in numbers):
            return {}
        return known

    def due(self, path: Path, now: Optional[float] = None) -> bool:
        """Whether the pause after the last failed try is over. A longer one than any means that the clock was set back."""
        now = time.time() if now is None else now
        wait = self._so_far(path).get("due", now) - now
        return wait <= 0 or wait > PACE_MAX_S

    def over(self, path: Path, what: Fate, now: Optional[float] = None, due: Optional[float] = None) -> bool:
        """Called after each failed try of the message at `path`: whether it was tried for as long as it is worth.
        `due`: when this try was planned, for a sender with pauses of its own. A gap counts for the reason of the try
        that ends it, so changing reasons cannot go on for ever."""
        now = time.time() if now is None else now
        known = self._so_far(path)
        last, spent, n = known.get("last", now), known.get("spent", {}), int(known.get("n", 0))
        pause = (known.get("due", now) if due is None else due) - last
        spent = {**spent, what.value: spent.get(what.value, 0.0) + counted_gap(last, now, min(pause, RETRY_PAUSE_MAX_S))}
        known = {"last": now, "due": now + min(2.0 ** min(n, 30), PACE_MAX_S), "n": n + 1, "spent": spent, "of": _identity(path)}
        kept = self._write(proactive_recovery.note_beside(path, ".tried"), known)
        return (spent[what.value] >= (RETRY_FOR_S if what is Fate.NO_CONNECTION else REFUSED_FOR_S)
                or not kept and abs(now - (known["of"] or [0, 0])[1] / 1e9) >= RETRY_FOR_S)

    def _write(self, note: Path, known: dict) -> bool:
        self._tried[str(note)] = known
        tmp = note.with_name(f".{note.name}.{os.getpid()}.tmp")
        try:
            note.parent.mkdir(exist_ok=True)
            tmp.write_text(json.dumps(known), encoding="utf-8")
            os.replace(tmp, note)
            return True
        except OSError as e:
            print(f"  [unsent] {note.stem}: how long it was tried is kept in memory only: {e}", flush=True)
            return False

    def forget(self, path: Path) -> None:
        note = proactive_recovery.note_beside(path, ".tried")
        self._tried.pop(str(note), None)
        try:
            note.unlink(missing_ok=True)
        except OSError:
            pass        # the next start removes it


def keep(path: Path, results_dir: Path, *, move: bool = False) -> bool:
    """Keep a message in `undelivered/`, never over an earlier one. `move` takes the file itself, for a claim no other
    step puts away. False when it could not be kept: it then stays where it is."""
    try:
        home = Path(results_dir) / "undelivered"
        home.mkdir(parents=True, exist_ok=True)
        stem = Path(path).name.split(".sending")[0].removesuffix(".txt")
        if not move:
            copy = home / f".{stem}.{os.getpid()}.{time.time_ns()}"
            shutil.copyfile(path, copy)
            path = copy
        names = (undelivered_quarantine.quarantine_name(stem, time.time_ns() + n) for n in range(64))
        undelivered_quarantine.place_as(Path(path), home, names)
        return True
    except OSError as e:
        print(f"  [unsent] {Path(path).name} could not be kept in undelivered/: {e}", flush=True)
        return False


_NOTE, _PROACTIVE_NOTE = "note-", "proactive-not-sent-"


def is_note(name) -> bool:
    """Whether this message, by its file's name or its id, is the one line about another: nothing is said about it."""
    return Path(name).name.startswith((_NOTE, _PROACTIVE_NOTE))


def _write_once(target: Path, words: str) -> bool:
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(words + "\n", encoding="utf-8")
        os.link(tmp, target)
        return True
    except FileExistsError:
        return True
    except OSError as e:
        print(f"  [unsent] {target.name} not written: {e}", flush=True)
        return False
    finally:
        tmp.unlink(missing_ok=True)


def note_id(message_id: str, chat: object = None) -> str:
    """The id a line about an answer goes under in the bridge's own list of answers. `chat` is written into it for a
    bridge that keeps that list in memory only (`chat_of_note`)."""
    return f"{_NOTE}{message_id}" if chat is None else f"{_NOTE}{int(str(chat))}.{message_id}"


def chat_of_note(name: str) -> Optional[int]:
    m = re.match(r"note-(-?\d+)\.", Path(name).name)
    return int(m.group(1)) if m else None


def note_as_answer(results_dir: Path, note: str, words: str) -> bool:
    """Queue the line as an answer of its own, for the place and the thread of the one it is about."""
    return _write_once(Path(results_dir) / f"{note}.txt", words)


def note_as_message(results_dir: Path, bridge: str, about: str, words: str, channel: Optional[str] = None) -> bool:
    """Queue the line as a message of the bridge's own: to `channel`, else to the owner."""
    key = re.sub(r"[^A-Za-z0-9_~-]", "_", Path(about).name.split(".")[0].removeprefix("proactive-"))[:80]
    lead = f"[channel: {channel}]\n" if channel else ""
    return _write_once(Path(results_dir) / proactive_filename(f"{_PROACTIVE_NOTE[len('proactive-'):]}{key}", bridge),
                       lead + words)


def end_message(claim: Path, results_dir: Path, bridge: str, what: Fate, channel: Optional[str] = None) -> bool:
    """A claimed message of the bridge's own that is not sent again: kept, and said once, to the owner when none of it
    could be delivered. False when it could not be kept; it stays claimed with its mark, so it is not sent again."""
    if not keep(claim, results_dir, move=True):
        return False
    if not is_note(claim.name):
        note_as_message(results_dir, bridge, claim.name, SAID.get(what) or given_up(bridge), channel if what in SAID else None)
    return True
