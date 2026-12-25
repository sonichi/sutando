"""What becomes of a chat message that did not go out whole: the one rule for the Slack, Telegram and Discord bridges.

A bridge says how many parts a person can already see and what went wrong; `fate` says what that means:

- PARTLY: some of it is in the chat. It is never sent again from its start.
- UNCONFIRMED: it may have arrived (a timeout, a server error). It is never sent again either.
- NO_CONNECTION: it surely never left. It is tried again for up to a day.
- REFUSED: the server said no. It is tried again for ten minutes.

The time is the time spent trying (`Tries`): asleep, or with the bridge off, no time passes.

The two times hold for the answers and the own messages of Slack and Telegram. Discord keeps its earlier ones: a
forwarded answer of which nothing went out is tried for a day, an own message as `send_failure_policy` says.

A message that is not sent again is kept in `results/undelivered/`, which the health check lists, and one line says so.
That line is a file of its own, so it waits while there is no connection. It is a message like any other, except that
nothing is ever said about it: it can't lead to a second line.

A bridge that ends in the middle of a send cannot say what became of it. Then the mark of `proactive_recovery` counts,
which is written before the send: the message is UNCONFIRMED.
"""
from __future__ import annotations

import errno
import os
import re
import shutil
import socket
import time
import urllib.error
from enum import Enum
from pathlib import Path
from typing import Optional

import undelivered_quarantine
from proactive_routing import proactive_filename

# Pauses of at most five minutes: a person may be waiting at a laptop that has just come back online.
RETRY_FOR_S = 24 * 3600.0
RETRY_PAUSE_MAX_S = 300.0
REFUSED_FOR_S = 600.0
# What one try may take by itself: two requests, each with its own limit of 30 seconds.
TRY_TAKES_MAX_S = 60.0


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


class Tries:
    """How long a bridge has tried to send each message: the time from one failed try to the next, added up. A gap
    counts as at most the pause that was planned before the try, and what a try may take. So ordinary tries count in
    full, a night asleep counts as one pause, and a clock set back as nothing. Kept in memory: a restart starts again,
    which can only lead to more tries.

    `pause_s`: the pause of a bridge that has the same one before every try."""

    def __init__(self, pause_s: float = RETRY_PAUSE_MAX_S):
        self._pause_s = pause_s
        self._tried: dict = {}

    def over(self, key: str, what: Fate, now: Optional[float] = None, due: Optional[float] = None) -> bool:
        """Called after each failed try: whether the message was tried for as long as it is worth. `due`: the time this
        try was planned for. A gap counts for the reason of the try that ends it, so changing reasons cannot go on
        for ever."""
        now = time.time() if now is None else now
        last, spent = self._tried.get(key, (now, {}))
        pause = self._pause_s if due is None else min(max(due - last, 0.0), RETRY_PAUSE_MAX_S)
        gap = min(max(now - last, 0.0), pause + TRY_TAKES_MAX_S)
        spent = {**spent, what: spent.get(what, 0.0) + gap}
        self._tried[key] = (now, spent)
        return spent[what] >= (RETRY_FOR_S if what is Fate.NO_CONNECTION else REFUSED_FOR_S)

    def forget(self, key: str) -> None:
        self._tried.pop(key, None)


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
