"""What becomes of a chat message that did not go out whole: the one rule for the Slack, Telegram and Discord bridges.

A bridge says how many parts a person can already see and what went wrong; `fate` says what that means:

- PARTLY: some of it is in the chat. It is never sent again from its start.
- UNCONFIRMED: it may have arrived (a timeout, a server error). It is never sent again either.
- NO_CONNECTION: it surely never left. It is tried again for up to a day.
- REFUSED: the server said no. It is tried again for ten minutes.

The time is the time spent trying (`Tries`): asleep, or with the bridge off, no time passes. It holds for own messages
and answers on all three, and for the voice and phone answers Discord forwards.

A message that is not sent again is kept in `results/undelivered/`, which the health check lists, and one line says so.
That line is a file of its own, so it waits while there is no connection. It is a message like any other, except that
nothing is ever said about it: it can't lead to a second line.

A bridge that ends in the middle of a send cannot say what became of it. Then the mark of `proactive_recovery` counts,
which is written before the send: the message is UNCONFIRMED. So is one that broke for a reason nobody here knows.

`Send` is what the bridges use.
"""
from __future__ import annotations

import contextlib
import errno
import glob
import hashlib
import json
import math
import os
import re
import shutil
import socket
import ssl
import time
import urllib.error
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

import dedup_recovery
import proactive_recovery
import undelivered_quarantine
from proactive_routing import proactive_filename
from result_markers import asker_and_place, asker_is_agent, without_request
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

_AGAIN = " Please ask me again."

# Only connecting ends this way. "No route" does too, but it can also come after the message was written.
_NOT_CONNECTED = frozenset({errno.ECONNREFUSED, errno.EADDRNOTAVAIL})
# By name, so that no bridge's library is imported here: aiohttp's connect errors, and refusals without a status.
_NEVER_CONNECTED = frozenset({"ClientConnectorError", "ConnectionTimeoutError"})
_SAID_NO = frozenset({"ProviderSendFailed", "RateLimited"})


def not_here(n: int = 1) -> str:
    """For whoever asked, where they asked, when `n` answers were refused or never left. It is a line like the others:
    where the place itself refuses the bridge, it does not arrive either, and nothing more is said."""
    return f"I couldn't send {'my answer' if n == 1 else f'{n} of my answers'} here.{_AGAIN}"


def given_up(bridge: str) -> str:
    """The line to the owner about a message that could not be delivered at all."""
    return f"I couldn't deliver one of my messages in {bridge.capitalize()}. I still have the text, so ask me if you want it."


def about_an_answer(what: Optional[Fate], whose: str) -> str:
    """The same for the owner about an answer somebody else waits for: `whose` says to whom, and where."""
    answer = f"my answer {whose}".rstrip()
    if what is Fate.PARTLY:
        return f"Part of {answer} couldn't be sent. I still have the text, so ask me if you want it."
    if what is Fate.UNCONFIRMED:
        return f"I couldn't confirm that {answer} arrived. I still have the text, so ask me if you want it."
    return f"I couldn't deliver {answer}. I still have the text, so ask me if you want it."


def too_big(error: Optional[BaseException]) -> bool:
    """Whether the server refused a post for its size: its status says so, no text is read."""
    return getattr(error, "status", None) == 413


def about_a_big_file(bridge: str, whose: str = "") -> str:
    answer = f"my answer {whose}".rstrip()
    return f"A file with {answer} was too big for {bridge.capitalize()}. Ask me if you want it another way."


def _is_a(error: BaseException, names: frozenset) -> bool:
    return any(base.__name__ in names for base in type(error).__mro__)


def _while_connecting(error: BaseException) -> bool:
    """Whether Python's own HTTP client was still connecting, the TLS handshake included; it sends nothing before."""
    at = error.__traceback__
    while at is not None:
        if at.tb_frame.f_code.co_name == "connect" and at.tb_frame.f_globals.get("__name__") == "http.client":
            return True
        at = at.tb_next
    return False


def never_connected(error: Optional[BaseException]) -> bool:
    """Whether no connection was made, so nothing can have arrived."""
    for _ in range(4):
        if isinstance(error, (socket.gaierror, ssl.SSLCertVerificationError)) or isinstance(error, BaseException) and (
                _is_a(error, _NEVER_CONNECTED) or _while_connecting(error)
                or isinstance(error, OSError) and error.errno in _NOT_CONNECTED):
            return True
        error = getattr(error, "reason", None)
        if not isinstance(error, BaseException):
            return False
    return False


def fate(shown: int, error: Optional[BaseException] = None) -> Fate:
    """What a send that did not succeed means: `shown` parts are in the chat, and `error` broke it, None when the
    server answered with a refusal. What is not known to be harmless is UNCONFIRMED."""
    if shown > 0:
        return Fate.PARTLY
    if error is None:
        return Fate.REFUSED
    status = error.code if isinstance(error, urllib.error.HTTPError) else getattr(error, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return Fate.REFUSED if 400 <= status < 500 and status != 408 else Fate.UNCONFIRMED
    if _is_a(error, _SAID_NO):
        return Fate.REFUSED
    return Fate.NO_CONNECTION if never_connected(error) else Fate.UNCONFIRMED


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


def goes_on(error: Optional[BaseException], shown: int = 0, fate_of=None) -> bool:
    """Whether something more may be sent after a part failed with `error`: only after a plain no, or no failure at
    all. After anything else the part may have arrived, or nobody is there."""
    return (fate_of(error) if fate_of and error is not None else fate(shown, error)) is Fate.REFUSED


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
            body = Path(path).read_bytes()
            if any(p.read_bytes() == body for p in home.glob(f"{glob.escape(stem)}*")):
                return True
            copy = home / f".{stem}.{os.getpid()}.{time.time_ns()}"
            shutil.copyfile(path, copy)
            try:
                with open(copy, "rb+") as fh:
                    os.fsync(fh.fileno())
            except OSError:
                copy.unlink(missing_ok=True)
                raise
            path = copy
        names = (undelivered_quarantine.quarantine_name(stem, time.time_ns() + n) for n in range(64))
        undelivered_quarantine.place_as(Path(path), home, names)
        return True         # its folder is flushed by `settle`, before the mark goes
    except OSError as e:
        print(f"  [unsent] {Path(path).name} could not be kept in undelivered/: {e}", flush=True)
        return False


_NOTE, _PROACTIVE_NOTE = "note-", "proactive-not-sent-"


def is_note(name) -> bool:
    """Whether this message, by its file's name or its id, is the one line about another: nothing is said about it."""
    return Path(name).name.startswith((_NOTE, _PROACTIVE_NOTE))


# Lines that are there, while their folder could not be flushed.
_NOT_FLUSHED: set = set()


def _write_once(target: Path, words: str) -> bool:
    """Whether the line is on disk now, flushed, so that "told" never outlives it. One that is there already counts once
    it is flushed too. One whose folder cannot be flushed does not count, but it can go out: once its bridge has taken it,
    it counts. So a disk that cannot flush folders at all does not end in silence."""
    if str(target) in _NOT_FLUSHED and not os.path.lexists(target):
        _NOT_FLUSHED.discard(str(target))
        return True

    def place(tmp, at):
        proactive_recovery.place_new(tmp, at)
        _NOT_FLUSHED.add(str(at))
    try:
        proactive_recovery.write_flushed(target, words + "\n", place)
        _NOT_FLUSHED.discard(str(target))
        return True
    except FileExistsError:
        try:
            proactive_recovery.flush_existing(target)
            _NOT_FLUSHED.discard(str(target))
            return True
        except FileNotFoundError:
            return True         # it is on its way to the person
        except OSError as e:
            _NOT_FLUSHED.add(str(target))
            error = e
    except OSError as e:
        error = e
    print(f"  [unsent] {target.name} not written: {error}", flush=True)
    return False


def note_id(message_id: str, chat: object = None) -> str:
    """The id a line about an answer goes under in the bridge's own list of answers. `chat` is written into it for a
    bridge that keeps that list in memory only (`chat_of_note`)."""
    return f"{_NOTE}{message_id}" if chat is None else f"{_NOTE}{int(str(chat))}.{message_id}"


def asked_by_note(name: str) -> Optional[str]:
    """The task a line queued by `note_id` with a chat is about; None for any other id."""
    m = re.match(r"note--?\d+\.(.+)", name)
    return m.group(1) if m else None


def chat_of_note(name: str) -> Optional[int]:
    m = re.match(r"note-(-?\d+)\.", Path(name).name)
    return int(m.group(1)) if m else None


def note_as_answer(results_dir: Path, note: str, words: str) -> bool:
    """Queue the line as an answer of its own, for the place and the thread of the one it is about."""
    return _write_once(Path(results_dir) / f"{note}.txt", words)


def message_note(results_dir: Path, bridge: str, about: str) -> Path:
    """The file of a line that goes out as a message of the bridge's own."""
    name = re.sub(r"(\.to-[a-z0-9]+)?(\.sending.*|\.txt)?$", "", Path(about).name).removeprefix("proactive-")
    key = re.sub(r"[^A-Za-z0-9_~-]", "_", name)[:80]
    return Path(results_dir) / proactive_filename(f"{_PROACTIVE_NOTE[len('proactive-'):]}{key}", bridge)


def note_as_message(results_dir: Path, bridge: str, about: str, words: str, channel: Optional[str] = None) -> bool:
    """Queue the line as a message of the bridge's own: to `channel`, else to the owner."""
    lead = f"[channel: {channel}]\n" if channel else ""
    return _write_once(message_note(results_dir, bridge, about), lead + words)


_ASKERS = ".asked-lines"
_ASKERS_KEPT_S = 7 * 24 * 3600.0


def tell_asker(results_dir: Path, tasks_dir: Path, bridge: str, task_id: str, place: object, new: Path, *,
               route: Callable[[], bool] = lambda: True, lead: str = "", big: bool = False) -> bool:
    """Queue the line for whoever asked `task_id`, in `place`, as the file `new`; False when it is not on disk, to be tried
    again. `route` is noted first: a line without one would never go out. `lead` is what the
    bridge puts before the words. The next answer to the same person in the same place is
    counted in a line that has not gone out yet, so one outage brings one line. `big`: the answer was a file over the
    limit, which has a line of its own."""
    text = dedup_recovery.task_text(tasks_dir, task_id)
    agent, (who, _where) = asker_is_agent(text), asker_and_place(text)
    if big:
        words = about_a_big_file(bridge)
        return route() and _write_once(new, lead + (without_request(words) if agent else words))
    key = hashlib.sha256(f"{bridge}\n{who or task_id}\n{place}".encode("utf-8", "surrogatepass")).hexdigest()[:32]
    record = Path(results_dir) / _ASKERS / key
    known = proactive_recovery.read_note(record)
    counted = known.get("counted") if isinstance(known.get("counted"), list) else []
    if task_id in counted:
        return True
    waiting = Path(results_dir) / Path(str(known.get("line") or "-")).name

    def words(n: int, ask: bool) -> str:
        return lead + (not_here(n) if ask else without_request(not_here(n)))
    # A line with a mark is being sent, or was: one that is out and could not be put away counts nobody any more.
    if counted and os.path.lexists(waiting) and not proactive_recovery.is_held(waiting) \
            and not proactive_recovery.begun_by_another(waiting):
        known = {**known, "counted": [*counted, task_id]}
        try:
            proactive_recovery.write_flushed(waiting, words(len(known["counted"]), known.get("ask") is True) + "\n", os.replace)
        except OSError as e:
            print(f"  [unsent] {waiting.name}: {task_id} could not be counted in it: {e}", flush=True)
            return False
    else:
        known = {"line": Path(new).name, "counted": [task_id], "ask": dedup_recovery.may_ask_again(results_dir, task_id, text)}
        if not (route() and _write_once(new, words(1, known["ask"]))):
            return False
    try:
        record.parent.mkdir(exist_ok=True)
        for old in record.parent.iterdir():
            with contextlib.suppress(FileNotFoundError):        # another bridge tidied it first
                if time.time() - old.stat().st_mtime > _ASKERS_KEPT_S:
                    old.unlink()
        proactive_recovery.write_flushed(record, json.dumps(known), os.replace)
    except OSError as e:        # the line is there; only the next one will not be joined to it
        print(f"  [unsent] {waiting.name}: who is counted in it could not be noted: {e}", flush=True)
    return True


class Send:
    """One message on its way to a chat: the one place that decides whether it is tried again, and that ends it.

    A bridge says what happened (`Fate`), and how its own queue works:

    - `again()` puts the message back for its next try;
    - `stop(what)` takes an answer out of the queue for good. Without it the message is a claim, which is moved to
      `undelivered/`;
    - `closed(what)` is told that a claim was moved there;
    - `busy()` lets go of a message that another running bridge is sending;
    - `say(line)` queues the line where an answer was asked for, and answers whether it is on disk, its route included.
      Without it, it goes to `channel`, else to the owner."""

    def __init__(self, message: Path, results_dir: Path, bridge: str, tries: Tries, *, again: Callable = lambda: None,
                 stop: Optional[Callable] = None, closed: Callable = lambda _what: None, busy: Callable = lambda: None,
                 say: Optional[Callable] = None, channel: Optional[str] = None, about: Optional[str] = None):
        self.message, self.results_dir, self.bridge, self.tries = Path(message), Path(results_dir), bridge, tries
        self.again, self.stop, self.closed, self.busy, self.say = again, stop, closed, busy, say
        self.channel, self.about, self.begun = channel, about or Path(message).name, False
        self._said: list = []

    def start(self, marks_itself: bool = False, due: Optional[float] = None) -> bool:
        """Ask before the first byte: True to go on and post it. Else it was dealt with here. `marks_itself`: whoever is
        about to post it, another process, places the mark. The line about another message goes out without one if it
        must: twice does no harm, silence does. `due` as in `failed`."""
        if marks_itself:
            state = proactive_recovery.begun_by_another(self.message) or proactive_recovery.SENDING
        else:
            state = proactive_recovery.begin(self.message, self.bridge)
        if state == proactive_recovery.NO_MARK and is_note(self.about):
            state = proactive_recovery.SENDING
        self.begun = state == proactive_recovery.SENDING
        if state == proactive_recovery.CUT_OFF:
            self.end(Fate.UNCONFIRMED)
        elif state == proactive_recovery.NO_MARK:
            self.failed(Fate.NO_CONNECTION, due=due)
        elif state in (proactive_recovery.BUSY, proactive_recovery.GONE):
            self.busy()
        return self.begun

    def failed(self, what: Optional[Fate], now: Optional[float] = None, due: Optional[float] = None) -> bool:
        """After a send that did not succeed. True: it will be tried again. False: it was ended. What is not one of the
        two harmless fates ends it, and before the send began nothing can have arrived."""
        if what not in (Fate.NO_CONNECTION, Fate.REFUSED, Fate.PARTLY):
            what = Fate.UNCONFIRMED if self.begun else Fate.NO_CONNECTION
        if what in (Fate.NO_CONNECTION, Fate.REFUSED) and not self.tries.over(self.message, what, now, due):
            if self.begun:
                proactive_recovery.clear_send(self.message)     # its own only; a script that placed one takes it away itself
            self.again()
            return True
        self.end(what)
        return False

    def end(self, what: Fate) -> bool:
        """Not sent again: kept, said once, taken out of the queue, and its mark last. False when it could not be taken
        out; its mark then holds it back, and the next start tries once more, without a second line.

        While the line cannot be written, the message stays where it is, ended and not yet told: its mark says so, and
        only the line is tried again (`tell_rest`, or the next start)."""
        with contextlib.suppress(ValueError):
            what = Fate(proactive_recovery.ended_as(self.message) or what)
        if what in (Fate.NO_CONNECTION, Fate.REFUSED) and not proactive_recovery.ended_as(self.message):
            # What came of the tries here says nothing about a send another mark tells of.
            standing = proactive_recovery.not_ours(self.message)
            if standing == proactive_recovery.BUSY:
                self.busy()
                return False
            what = Fate.UNCONFIRMED if standing else what
        owed = not is_note(self.about) and not proactive_recovery.was_told(self.message)
        # One that was delivered, and could not be put away, is told without having ended.
        if self.stop is not None and (owed or not is_note(self.about) and proactive_recovery.ended_as(self.message)):
            keep(self.message, self.results_dir)
        if owed:
            proactive_recovery.note_ended(self.message, what.value)
            if not self._tell(what):
                print(f"  [unsent] {self.message.name}: ended, and the line about it is not written yet", flush=True)
                self.tries.over(self.message, what)
                proactive_recovery.hold(self.message)
                _UNTOLD[str(self.message)] = (self, what)
                return False
            proactive_recovery.note_told(self.message)
        proactive_recovery.let_go(self.message)
        if self.stop is not None:
            self.stop(what)
            if os.path.lexists(self.message):
                proactive_recovery.hold(self.message)
                return False
        elif keep(self.message, self.results_dir, move=True):
            self.closed(what)
        else:
            return False
        self._forget()
        return True

    def _tell(self, what: Fate) -> bool:
        line = SAID.get(what) or given_up(self.bridge)
        try:
            if self.say is not None:
                return self.say(line) is True
            return note_as_message(self.results_dir, self.bridge, self.about, line, self.channel if what in SAID else None)
        except Exception as e:  # noqa: BLE001 - not written is not told, whatever the reason
            print(f"  [unsent] the line about {self.message.name} was not written: {e}", flush=True)
            return False

    def once(self, name: str, write: Callable) -> bool:
        """For a `say` of several steps: one that is done is not done again when a later one fails."""
        done = [*proactive_recovery.said_already(self.message), *self._said]
        if name in done:
            return True
        if write() is False:
            return False
        self._said.append(name)
        proactive_recovery.note_said(self.message, [*done, name])
        return True

    def done(self) -> None:
        """It was delivered, and the bridge has put it away. One that is still in the queue is never sent again: its mark
        stays, and the next start puts it away."""
        self.tries.forget(self.message)
        if proactive_recovery.settle(self.message) or not os.path.lexists(self.message):
            return
        proactive_recovery.note_told(self.message)      # nothing is owed to anybody
        proactive_recovery.hold(self.message)

    def _forget(self) -> None:
        self.tries.forget(self.message)
        proactive_recovery.settle(self.message)


# Ended here, and the line about it could not be written yet.
_UNTOLD: dict = {}


def tell_rest() -> None:
    """Called on every pass of a bridge's loop: the lines that are still owed, each after its pause, and the marks that
    could not go yet."""
    proactive_recovery.settle_rest()
    for name, (send, what) in list(_UNTOLD.items()):
        if not os.path.lexists(send.message):
            del _UNTOLD[name]
        elif send.tries.due(send.message):
            del _UNTOLD[name]
            try:
                send.end(what)
            except Exception as e:  # noqa: BLE001 - it is still held; the next start goes on with it
                print(f"  [unsent] {send.message.name} was not put away: {e}", flush=True)
