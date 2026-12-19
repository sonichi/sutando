#!/usr/bin/env python3
"""Claude Code's "This session belongs to another account" dialogs: one recogniser, the verified answer, and its record.

After the sign-in a session shares changes account, the session's next request stops on two screens:

    ACCOUNT  "This session belongs to another account" · "Logged in as <email>"
             rows: Exit Claude Code / Change login / Copy to <email> and continue
    COPY     "Copy this session to <email>?" · rows: Continue / Go Back

Escape on ACCOUNT exits the CLI, so no caller sends it to either screen (`shown`). `answer` moves the
selection to the row named by its text (moves computed from the captured rows), reads the pane again,
and presses Enter only through a fence that holds while that selected row is drawn; it sends no key
but Up, Down and Enter. It takes the account the caller expects and answers nothing for another one.

Record (`note`, the one writer): `state/session-account-answers.json`
    {"v": 1, "switches": {<switch ref>: {"at": <first event, s>, "answered": [seat], "carded": [seat],
                                         "told": bool}}}
bounded to MAX_SWITCHES newest refs, replaced whole under its lock. Each event is also one JSON line in
`logs/account-move.log` (seat, expected account label, outcome). The owner is told once per switch, at
its first automatic answer. A record that cannot be written stops nothing.
"""
from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Tuple

_SRC = Path(__file__).resolve().parents[1]
sys.path[:0] = [] if str(_SRC) in sys.path else [str(_SRC)]

KIND = "session-account"
ACCOUNT, COPY = "account", "copy"
# The pane_gate signature for KIND: either screen's title.
SIGNATURE = re.compile(r"This session belongs to another account|Copy this session to \S+@\S+\?")
_SGR = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_EDGES = " \t│┃║|╭╮╰╯─━"
_MARKS = ("❯", "›")
_HINT = re.compile(r"Enter to confirm", re.I)
_ACCOUNT_TITLE = re.compile(r"This session belongs to another account")
_COPY_TITLE = re.compile(r"Copy this session to (\S+@[^\s?]+)\?")
_LOGGED_IN = re.compile(r"^Logged in as\s+(\S+@\S+)$")
_EMAIL = re.compile(r"[^\s@]{1,64}@[^\s@]{1,190}")
COPY_ROWS = ("Continue", "Go Back")
CONTINUE = "Continue"

ANSWERED, NOT_SHOWN, MISMATCH = "answered", "not-shown", "other-account"
UNVERIFIED, UNCONFIRMED = "unverified", "unconfirmed"
MOVE_KEYS = ("Up", "Down")
SETTLE_S = 0.4
WAIT_S = 6.0


@dataclass(frozen=True)
class Dialog:
    stage: str
    email: str
    rows: Tuple[str, ...]
    caret: Optional[int]
    lines: Tuple[str, ...]  # each row as drawn (attributes removed), for the fence


def _clean(line: str) -> str:
    return line.strip(_EDGES)


def _row(line: str) -> Tuple[bool, str]:
    text = _clean(line)
    for mark in _MARKS:
        if text.startswith(mark):
            return True, text[len(mark):].strip()
    return False, text


def same_email(a: Optional[str], b: Optional[str]) -> bool:
    a, b = (a or "").strip(), (b or "").strip()
    return bool(a) and a.lower() == b.lower()


def target_label(stage: str, email: str) -> str:
    return f"Copy to {email} and continue" if stage == ACCOUNT else CONTINUE


def parse(text: Optional[str]) -> Optional[Dialog]:
    """The live dialog of KIND on `text`, else None: its last title, an email, its rows up to the key
    hint under them, at most one selected. Anything else (a wrapped row, an unknown line between the
    rows) is None, so a reworded or cut screen is never answered."""
    lines = [_SGR.sub("", ln).rstrip() for ln in (text or "").splitlines()]
    titles = [i for i, ln in enumerate(lines) if _ACCOUNT_TITLE.search(ln) or _COPY_TITLE.search(ln)]
    if not titles:
        return None
    top = titles[-1]
    hint = next((j for j in range(top + 1, len(lines)) if _HINT.search(lines[j])), None)
    if hint is None:
        return None
    copy = _COPY_TITLE.search(lines[top])
    if copy:
        stage, email, body = COPY, copy.group(1), lines[top + 1:hint]
    else:
        found = [(k, _LOGGED_IN.match(_clean(lines[k]))) for k in range(top + 1, hint)]
        found = [(k, m) for k, m in found if m]
        if len(found) != 1:
            return None
        k, m = found[0]
        stage, email, body = ACCOUNT, m.group(1), lines[k + 1:hint]
    if not _EMAIL.fullmatch(email):
        return None
    rows = [(i, *_row(ln)) for i, ln in enumerate(body) if _clean(ln)]
    if stage == COPY:
        # The rows are the block under the body text: the known labels, and only them.
        rows = rows[-len(COPY_ROWS):]
        if sorted(r[2] for r in rows) != sorted(COPY_ROWS):
            return None
    if not rows or any(b[0] - a[0] != 1 for a, b in zip(rows, rows[1:])):
        return None
    marked = [n for n, r in enumerate(rows) if r[1]]
    return Dialog(stage, email, tuple(r[2] for r in rows), marked[0] if len(marked) == 1 else None,
                  tuple(body[r[0]] for r in rows))


def shown(text: Optional[str]) -> bool:
    """Either screen is on `text`, parsed or not: a caller about to press Escape must not."""
    return bool(SIGNATURE.search(_SGR.sub("", text or "")))


def target(d: Dialog) -> Optional[int]:
    want = target_label(d.stage, d.email)
    hits = [i for i, r in enumerate(d.rows) if r == want]
    return hits[0] if len(hits) == 1 else None


def moves(d: Dialog) -> list:
    """The arrow keys that take the selection from its row to the target row, from the rows read."""
    t = target(d)
    if t is None or d.caret is None:
        return []
    return ["Down" if t > d.caret else "Up"] * abs(t - d.caret)


def row_search(row: str) -> str:
    """tmux's `#{C/r:…}` for one screen row reading exactly `row`: letters, digits and spaces literal,
    a run of non-ASCII as `[^ ]+`, anything else as `.`, so no format syntax reaches tmux."""
    body = re.sub(r"[^\x00-\x7f]+", "\x00", row.rstrip())
    body = "".join(c if c.isalnum() or c == " " else "[^ ]+" if c == "\x00" else "." for c in body)
    return "#{C/r:^%s *$}" % body


def fence(pane_pid: int, row: str) -> str:
    """The condition tmux checks in the same command as the Enter: the pane's process, and `row` drawn."""
    return "#{&&:#{==:#{pane_pid},%d},#{!=:%s,0}}" % (int(pane_pid), row_search(row))


DIALOG, GONE, UNREAD = "dialog", "gone", "unread"


def look(read: Callable[[], Optional[str]]) -> Tuple[str, Optional[Dialog]]:
    """(DIALOG, the screen), (GONE, None) only for a readable capture showing neither screen, or
    (UNREAD, None): no capture, an empty one, a failed read, or a screen of KIND it cannot parse."""
    try:
        text = read()
    except Exception:  # noqa: BLE001 - a failed read is never evidence the screen is gone
        return UNREAD, None
    if not text or not text.strip():
        return UNREAD, None
    d = parse(text)
    if d is not None:
        return DIALOG, d
    return (UNREAD, None) if shown(text) else (GONE, None)


def answer(read: Callable[[], Optional[str]], move: Callable[[str], bool], enter: Callable[[str], str],
           email: str, *, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
           settle_s: float = SETTLE_S, wait_s: float = WAIT_S) -> str:
    """Continue the session on `email` through both screens. `enter(row)` presses Enter only while
    `row` is drawn ("sent", "not-sent", "unknown"). ANSWERED only once the COPY screen was answered and a
    readable capture then shows neither screen. Else NOT_SHOWN (none on a readable screen, no key sent),
    MISMATCH (another account), UNVERIFIED (a readable screen with the selection elsewhere: no Enter) or
    UNCONFIRMED (a capture could not be read or parsed, or the screen did not move on as it must); either
    of the last two stops the attempt with no further key."""
    seen, d = look(read)
    if seen != DIALOG:
        return NOT_SHOWN if seen == GONE else UNCONFIRMED
    while True:
        if not same_email(d.email, email):
            return MISMATCH
        t = target(d)
        if t is None or d.caret is None:
            return UNVERIFIED
        for key in moves(d):
            if key not in MOVE_KEYS or not move(key):
                return UNVERIFIED
        if d.caret != t:
            sleep(settle_s)
        seen, now = look(read)
        if seen != DIALOG:
            return UNCONFIRMED
        if now.stage != d.stage or now.rows != d.rows or now.caret != t or not same_email(now.email, email):
            return UNVERIFIED
        sent = enter(now.lines[t])
        if sent != "sent":
            return UNVERIFIED if sent == "not-sent" else UNCONFIRMED
        end = clock() + wait_s
        while True:
            sleep(settle_s)
            seen, nxt = look(read)
            if seen == UNREAD:
                return UNCONFIRMED
            if seen == GONE:
                return ANSWERED if d.stage == COPY else UNCONFIRMED
            if nxt.stage != d.stage:
                break
            if clock() >= end:
                return UNCONFIRMED
        if not (d.stage == ACCOUNT and nxt.stage == COPY):
            return UNCONFIRMED
        d = nxt


# ---- the record -----------------------------------------------------------------------------------

RECORD = "session-account-answers.json"
LOG = ("logs", "account-move.log")
MAX_SWITCHES = 8
SEATS_MAX = 32
CORE = "core"


def _record_path(workspace: Path) -> Path:
    from workspace_default import status_path
    return status_path(RECORD, Path(workspace))


def _lock(workspace: Path):
    from file_lock import locked_file
    return locked_file(_record_path(workspace).with_suffix(".lock"))


def _read(workspace: Path) -> dict:
    try:
        data = json.loads(_record_path(workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    got = data.get("switches") if isinstance(data, dict) else None
    return {k: v for k, v in got.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(got, dict) else {}


def carded(workspace: Path, ref: str, seat: str) -> bool:
    """Whether this seat already had its card for switch `ref`."""
    return seat in (_read(workspace).get(ref) or {}).get("carded", [])


def _seats(entry: dict, key: str) -> list:
    got = entry.get(key)
    return [s for s in got if isinstance(s, str)][:SEATS_MAX] if isinstance(got, list) else []


def told_line(label: str, seat: str) -> str:
    return (f"After the account switch, Claude Code asked whether {('the core' if seat == CORE else seat)} "
            f"should continue on {label or 'the new account'}. I confirmed it on that account. Other "
            "sessions that ask the same are confirmed the same way, with no further message.")


def note(workspace: Path, ref: str, seat: str, outcome: str, label: str = "", by: str = "monitor",
         now: Optional[float] = None) -> dict:
    """Record one event for `seat` under switch `ref` ("answered", "carded" or another outcome), log it,
    and tell the owner at the switch's first answer. Returns {"told": bool, "logged": bool}."""
    from local_record import write_text_whole, write_whole
    now = time.time() if now is None else now
    out = {"told": False, "logged": False}
    try:
        log = Path(workspace).joinpath(*LOG)
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": int(now), "event": KIND, "seat": seat, "expected": label,
                                 "outcome": outcome, "by": by, "switch": ref}, ensure_ascii=False) + "\n")
        out["logged"] = True
    except OSError:
        pass
    if not ref or outcome not in (ANSWERED, "carded"):
        return out
    try:
        with _lock(workspace):
            switches = _read(workspace)
            entry = dict(switches.get(ref) or {"at": int(now)})
            key = "answered" if outcome == ANSWERED else "carded"
            entry[key] = sorted(set(_seats(entry, key)) | {seat})[:SEATS_MAX]
            tell = outcome == ANSWERED and not entry.get("told")
            entry["told"] = bool(entry.get("told")) or tell
            switches[ref] = entry
            kept = sorted(switches.items(), key=lambda kv: kv[1].get("at") or 0)[-MAX_SWITCHES:]
            write_whole(_record_path(workspace), {"v": 1, "switches": dict(kept)})
        if tell:
            from proactive_routing import proactive_filename
            write_text_whole(Path(workspace) / "results" / proactive_filename(f"session-account-{int(now * 1000)}"),
                             f"[dm-only]\n{told_line(label, seat)}\n")
            out["told"] = True
    except (OSError, ValueError):
        pass
    return out


def card_guard(session: str, ref: Optional[str]) -> str:
    """One card per seat per switch: the guard a KIND card carries."""
    return f"{KIND}:{session}:{ref or 'none'}"
