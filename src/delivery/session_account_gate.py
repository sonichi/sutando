#!/usr/bin/env python3
"""Claude Code's "This session belongs to another account" dialogs: one recogniser, the verified answer, and its record.

After the sign-in a session shares changes account, the session's next request stops on two screens:

    ACCOUNT  "This session belongs to another account" · "Logged in as <email>"
             rows: Exit Claude Code / Change login / Copy to <email> and continue
    COPY     "Copy this session to <email>?" · rows: Continue / Go Back

Escape on ACCOUNT exits the CLI. The shared key sender (tmux_pane_keys) refuses every confirm or cancel
key while either title is drawn, checked by the tmux server in the same command as the key; this
module and that sender share the titles (`pane_key_policy.ACCOUNT_SCREEN_TITLES`). `answer` is the one exception: it moves the
selection to the row named by its text and presses Enter, each key fenced by the tmux server on the
pane incarnation its capture read (pane id, process, foreground command), the screen's exact title
row, the exact "Logged in as" row on ACCOUNT, and for Enter the exact selected row as drawn.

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

from pane_key_policy import ACCOUNT_SCREEN_SHOWN, ACCOUNT_SCREEN_TITLES  # noqa: E402

KIND = "session-account"
ACCOUNT, COPY = "account", "copy"
# Either screen's title alone on its row: the pane_gate signature, and the sender's Escape refusal.
SIGNATURE = re.compile("|".join(f"(?:{t})" for t in ACCOUNT_SCREEN_TITLES), re.M)
_SGR = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_EDGES = " \t│┃║|╭╮╰╯─━"
_MARKS = ("❯", "›")
_HINT = re.compile(r"Enter to confirm", re.I)
_ACCOUNT_TITLE = re.compile(ACCOUNT_SCREEN_TITLES[0])
_COPY_TITLE = re.compile(r"^[^A-Za-z0-9]*Copy this session to (\S+@[^\s?]+)\?[^A-Za-z0-9]*$")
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
class Pane:
    """The pane incarnation one capture read, in the same tmux command as the capture."""
    pane_id: str
    pid: int
    command: str


@dataclass(frozen=True)
class Dialog:
    """One screen as parsed. `lines`, `title` and `account` are its rows as drawn (attributes removed):
    each row, the title row, and on ACCOUNT the "Logged in as" row, which the fences match exactly."""
    stage: str
    email: str
    rows: Tuple[str, ...]
    caret: Optional[int]
    lines: Tuple[str, ...]
    title: str = ""
    account: str = ""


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


def account_rows(email: str) -> Tuple[str, ...]:
    return ("Exit Claude Code", "Change login", f"Copy to {email} and continue")


def parse(text: Optional[str]) -> Optional[Dialog]:
    """The live dialog of KIND on `text`, else None: its last title, an email, its rows up to the key
    hint under them (exactly the screen's known rows), at most one selected. Anything else (a wrapped
    row, an unknown or extra row) is None, so a reworded or cut screen is never answered."""
    lines = [_SGR.sub("", ln).rstrip() for ln in (text or "").splitlines()]
    titles = [i for i, ln in enumerate(lines) if _ACCOUNT_TITLE.search(ln) or _COPY_TITLE.search(ln)]
    if not titles:
        return None
    top = titles[-1]
    hint = next((j for j in range(top + 1, len(lines)) if _HINT.search(lines[j])), None)
    if hint is None:
        return None
    copy = _COPY_TITLE.search(lines[top])
    account = ""
    if copy:
        stage, email, body = COPY, copy.group(1), lines[top + 1:hint]
    else:
        found = [(k, _LOGGED_IN.match(_clean(lines[k]))) for k in range(top + 1, hint)]
        found = [(k, m) for k, m in found if m]
        if len(found) != 1:
            return None
        k, m = found[0]
        stage, email, body, account = ACCOUNT, m.group(1), lines[k + 1:hint], lines[k]
    if not _EMAIL.fullmatch(email):
        return None
    rows = [(i, *_row(ln)) for i, ln in enumerate(body) if _clean(ln)]
    known = COPY_ROWS if stage == COPY else account_rows(email)
    # COPY's rows are the block under its body text; ACCOUNT's are every row under "Logged in as".
    rows = rows[-len(known):] if stage == COPY else rows
    if sorted(r[2] for r in rows) != sorted(known):
        return None
    if any(b[0] - a[0] != 1 for a, b in zip(rows, rows[1:])):
        return None
    marked = [n for n, r in enumerate(rows) if r[1]]
    return Dialog(stage, email, tuple(r[2] for r in rows), marked[0] if len(marked) == 1 else None,
                  tuple(body[r[0]] for r in rows), lines[top], account)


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


# Characters tmux's format parser or this ERE escaping cannot carry exactly: such a row is refused.
_UNCARRIED = re.compile(r"[#{},\\\x00-\x1f\x7f]")
_ERE_SPECIAL = re.compile(r"([.\[\]()*+?|^$])")
_COMMAND = re.compile(r"[A-Za-z0-9._+-]{1,64}")


def exact_row(row: str) -> Optional[str]:
    """tmux's `#{C/r:…}` matching one screen row reading exactly `row` (trailing blanks aside, which
    tmux drops too): every character literal. None when a character cannot be carried exactly."""
    row = row.rstrip()
    if not row or _UNCARRIED.search(row):
        return None
    return "#{C/r:^%s$}" % _ERE_SPECIAL.sub(r"\\\1", row)


def _all(terms) -> Optional[str]:
    if any(t is None for t in terms):
        return None
    out = terms[-1]
    for t in reversed(terms[:-1]):
        out = "#{&&:%s,%s}" % (t, out)
    return out


def screen_fence(pane: Pane, d: Dialog) -> Optional[str]:
    """What every key of the answer requires at delivery: the pane incarnation the capture read, and
    this screen still drawn (its exact title row; on ACCOUNT also its exact "Logged in as" row)."""
    if not re.fullmatch(r"%\d+", pane.pane_id) or not _COMMAND.fullmatch(pane.command or ""):
        return None
    drawn = [exact_row(d.title)] + ([exact_row(d.account)] if d.stage == ACCOUNT else [])
    return _all(["#{==:#{pane_id},%s}" % pane.pane_id, "#{==:#{pane_pid},%d}" % int(pane.pid),
                 "#{==:#{pane_current_command},%s}" % pane.command, ACCOUNT_SCREEN_SHOWN]
                + ["#{!=:%s,0}" % r if r else None for r in drawn])


def enter_fence(pane: Pane, d: Dialog, t: int) -> Optional[str]:
    """screen_fence, and the selected row exactly as drawn."""
    row = exact_row(d.lines[t])
    return _all([screen_fence(pane, d), "#{!=:%s,0}" % row if row else None])


DIALOG, GONE, UNREAD = "dialog", "gone", "unread"
Capture = Tuple[str, Pane]


def look(read: Callable[[], Optional[Capture]]) -> Tuple[str, Optional[Dialog], Optional[Pane]]:
    """(DIALOG, the screen, its pane), (GONE, None, its pane) only for a readable capture showing
    neither screen, or (UNREAD, None, None): no capture, an empty one, a failed read, or a screen of KIND
    it cannot parse."""
    try:
        got = read()
    except Exception:  # noqa: BLE001 - a failed read is never evidence the screen is gone
        return UNREAD, None, None
    text, pane = got if isinstance(got, tuple) and len(got) == 2 else (None, None)
    if not isinstance(pane, Pane) or not text or not text.strip():
        return UNREAD, None, None
    d = parse(text)
    if d is not None:
        return DIALOG, d, pane
    return (UNREAD, None, None) if shown(text) else (GONE, None, pane)


def answer(read: Callable[[], Optional[Capture]], send: Callable[[Pane, str, str, bool], str],
           email: str, *, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
           settle_s: float = SETTLE_S, wait_s: float = WAIT_S) -> str:
    """Continue the session on `email` through both screens. `read()` is (text, Pane) from one capture;
    `send(pane, predicate, key, answer)` sends `key` to that pane only while the tmux server finds
    `predicate` true ("sent", "not-sent", "unknown"). ANSWERED only once the COPY screen was answered and a
    readable capture of the same pane incarnation then shows neither screen. Else NOT_SHOWN, MISMATCH,
    UNVERIFIED (no Enter: the selection, or a fence, could not be had) or UNCONFIRMED (a capture could not
    be read or parsed, the pane changed, or the screen did not move on as it must); no further key."""
    seen, d, origin = look(read)
    if seen != DIALOG:
        return NOT_SHOWN if seen == GONE else UNCONFIRMED
    while True:
        if not same_email(d.email, email):
            return MISMATCH
        t = target(d)
        fence = screen_fence(origin, d)
        if t is None or d.caret is None or fence is None:
            return UNVERIFIED
        for key in moves(d):
            sent = send(origin, fence, key, False) if key in MOVE_KEYS else "not-sent"
            if sent != "sent":
                return UNVERIFIED if sent == "not-sent" else UNCONFIRMED
        if d.caret != t:
            sleep(settle_s)
        seen, now, pane = look(read)
        if seen != DIALOG or pane != origin:
            return UNCONFIRMED
        if now.stage != d.stage or now.rows != d.rows or now.caret != t or not same_email(now.email, email):
            return UNVERIFIED
        fence = enter_fence(origin, now, t)
        if fence is None:
            return UNVERIFIED
        sent = send(origin, fence, "Enter", True)
        if sent != "sent":
            return UNVERIFIED if sent == "not-sent" else UNCONFIRMED
        end = clock() + wait_s
        while True:
            sleep(settle_s)
            seen, nxt, pane = look(read)
            if seen == UNREAD or pane != origin:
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
