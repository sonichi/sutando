#!/usr/bin/env python3
"""Claude Code's "This session belongs to another account" dialogs: one recogniser, the verified answer, and its record.

After the sign-in a session shares changes account, the session's next request stops on two screens:

    ACCOUNT  "This session belongs to another account" · "Logged in as <email>"
             rows: Exit Claude Code / Change login / Copy to <email> and continue
                   (and, on newer builds, "Continue, and don't ask again for <start> → <email>")
    COPY     "Copy this session to <email>?" · rows: Continue / Go Back
    CONTINUE_AS  "Continue this session as <email>" (after the "don't ask again" row) · rows: Continue / Go Back

Escape on ACCOUNT exits the CLI. The shared key sender (tmux_pane_keys) refuses every confirm or cancel
key while any of the three titles is drawn, checked by the tmux server in the same command as the key; this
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Tuple

_SRC = Path(__file__).resolve().parents[1]
sys.path[:0] = [] if str(_SRC) in sys.path else [str(_SRC)]

from pane_key_policy import ACCOUNT_SCREEN_SHOWN, ACCOUNT_SCREEN_TITLES  # noqa: E402

KIND = "session-account"
ACCOUNT, COPY, CONTINUE_AS = "account", "copy", "continue-as"
# The screens that ask the second question; each is answered only inside the flow that opened it.
SECOND = (COPY, CONTINUE_AS)
# Any screen's title alone on its row: the pane_gate signature, and the sender's Escape refusal.
SIGNATURE = re.compile("|".join(f"(?:{t})" for t in ACCOUNT_SCREEN_TITLES), re.M)
_SGR = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_EDGES = " \t│┃║|╭╮╰╯─━"
_MARKS = ("❯", "›")
_HINT = re.compile(r"Enter to confirm", re.I)
_ACCOUNT_TITLE = re.compile(ACCOUNT_SCREEN_TITLES[0])
# The account as the screen shows it: the address, then the organisation in parentheses when it has one.
# The organisation may hold parentheses itself; `account_text` reads the whole text or none of it.
_COPY_TITLE = re.compile(r"^[^A-Za-z0-9]*Copy this session to ((\S+@[^\s?]+)(?: \(.*\))?)\?[^A-Za-z0-9]*$")
_CONTINUE_TITLE = re.compile(r"^[^A-Za-z0-9]*Continue this session as ((\S+@[^\s?]+)(?: \(.*\))?)[^A-Za-z0-9]*$")
_LOGGED_IN = re.compile(r"^Logged in as\s+((\S+@\S+)(?: \(.*\))?)$")
_STARTED_AS = re.compile(r"^Started as\s+(\S.*)$")
_EMAIL = re.compile(r"[^\s@]{1,64}@[^\s@]{1,190}")
COPY_ROWS = ("Continue", "Go Back")
CONTINUE = "Continue"
# The first screen's optional fourth row skips this question for good. It is chosen only for a pair the
# owner approved (the caller's check) that names no organisation (`picks_dont_ask`).
CHOOSE_DONT_ASK_AGAIN = True

FIRST_ANSWERED = "first-answered"
ANSWERED, NOT_SHOWN, MISMATCH = "answered", "not-shown", "other-account"
UNVERIFIED, UNCONFIRMED = "unverified", "unconfirmed"
MOVE_KEYS = ("Up", "Down")
DRAWN = ("cursor_y", "cursor_x", "history_size", "pane_height", "pane_width")  # what Pane.drawn holds, in tmux's names
SELECT_POLLS = 6
SETTLE_S = 0.4
WAIT_S = 6.0


@dataclass(frozen=True)
class Pane:
    """The pane incarnation one capture read, in the same tmux command as the capture."""
    pane_id: str
    pid: int
    command: str
    # What DRAWN names, at the capture: never part of who the pane is.
    drawn: Optional[Tuple[int, ...]] = field(default=None, compare=False)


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
    shown: str = ""     # the account as drawn: address, and "(organisation)" when the screen gives one
    started: str = ""   # ACCOUNT: the "Started as" text, and its row as drawn
    started_line: str = ""


_ACCOUNT_TEXT = re.compile(r"^(\S+@[^\s()\u2026]+)(?: \((.+)\))?$")


def account_text(text: Optional[str]) -> Optional[Tuple[str, str]]:
    """(address, organisation) of an account line the screen draws, "" for none, only when the WHOLE text parses
    as an address and, if anything follows, one balanced " (organisation)" and nothing else. Text that is cut
    ("…"), wrapped (unclosed), or followed by more is None: unreadable, never "no organisation"."""
    m = _ACCOUNT_TEXT.fullmatch((text or "").strip())
    if not m:
        return None
    org = m.group(2) or ""
    depth = 0
    for ch in org:
        depth += (ch == "(") - (ch == ")")
        if depth < 0:
            return None
    if depth or "\u2026" in org or (m.group(2) is not None and not org.strip()):
        return None
    return m.group(1), org


def _clean(line: str) -> str:
    return line.strip(_EDGES)


def _row(line: str) -> Tuple[bool, str]:
    text = _clean(line)
    for mark in _MARKS:
        if text.startswith(mark):
            return True, text[len(mark):].strip()
    return False, text


@dataclass(frozen=True)
class Account:
    """The copy an answer may make: the session's start account (the "Started as" text), the address it is
    copied to, and that address's organisation as the screen draws it ("" when it draws none)."""
    start: str
    email: str
    org: str = ""


def org_of(d: "Dialog") -> Optional[str]:
    """The organisation the screen draws after the address, "" for none; None when it cannot be read."""
    got = account_text(d.shown)
    return got[1] if got and got[0] == d.email else None


def matches(d: "Dialog", account: Account) -> bool:
    """The screen names exactly `account`: its address (without case), its organisation (exactly: a screen
    that draws none never matches an account that has one), and on the first screen its start account."""
    return (same_email(d.email, account.email) and org_of(d) == account.org
            and (d.stage != ACCOUNT or d.started == account.start))


def same_account(d: "Dialog", first: "Dialog") -> bool:
    """`d` names the account the first screen did, exactly as drawn, organisation included."""
    return d.shown == first.shown


def account_of(d: "Dialog") -> Optional[Account]:
    """The pair a first screen asks about, for the owner's consent; None when it cannot be read whole."""
    org = org_of(d)
    if d.stage != ACCOUNT or not d.started or org is None:
        return None
    return Account(d.started, d.email, org)


def same_email(a: Optional[str], b: Optional[str]) -> bool:
    a, b = (a or "").strip(), (b or "").strip()
    return bool(a) and a.lower() == b.lower()


def copy_label(shown: str) -> str:
    return f"Copy to {shown} and continue"


def dont_ask_label(started: str, shown: str) -> str:
    return f"Continue, and don't ask again for {started} → {shown}"


def account_rows(shown: str, started: str = "") -> Tuple[Tuple[str, ...], ...]:
    """The row sets the first screen is known to draw: three rows, or four with "don't ask again"."""
    base = ("Exit Claude Code", "Change login", copy_label(shown))
    return (base, base + (dont_ask_label(started, shown),)) if started else (base,)


def _unwrapped(rows: list, drawn: list, label: str) -> Tuple[list, list]:
    """`rows` and `drawn` with `label` ("don't ask again", which names both accounts) joined to one row where a
    narrow screen wraps it: only its exact words, over unselected lines. Drawn as "", it can't be chosen."""
    for n, (i, selected, text) in enumerate(rows):
        end = n + 1
        while end < len(rows) and not rows[end][1] and text and label.startswith(text + " "):
            text = f"{text} {rows[end][2]}"
            end += 1
            if text == label:
                return rows[:n] + [(i, selected, text)] + rows[end:], drawn[:n] + [""] + drawn[end:]
    return rows, drawn


def parse(text: Optional[str]) -> Optional[Dialog]:
    """The live dialog of KIND on `text`, else None: its last title, an email, its rows up to the key
    hint under them (exactly the screen's known rows), at most one selected, nothing drawn below the hint.
    Anything else (another wrapped row, an unknown or extra row, any text further down) is None, so a reworded, cut
    or old screen is never answered."""
    lines = [_SGR.sub("", ln).rstrip() for ln in (text or "").splitlines()]
    titles = [i for i, ln in enumerate(lines)
              if _ACCOUNT_TITLE.search(ln) or _COPY_TITLE.search(ln) or _CONTINUE_TITLE.search(ln)]
    if not titles:
        return None
    top = titles[-1]
    hint = next((j for j in range(top + 1, len(lines)) if _HINT.search(lines[j])), None)
    if hint is None or any(_clean(ln) for ln in lines[hint + 1:]):
        return None  # the live question is the last thing drawn: under its key hint only blanks and its frame's edge
    copy = _COPY_TITLE.search(lines[top]) or _CONTINUE_TITLE.search(lines[top])
    account = started = started_line = ""
    if copy:
        stage = CONTINUE_AS if _CONTINUE_TITLE.search(lines[top]) else COPY
        shown_as, email, body = copy.group(1), copy.group(2), lines[top + 1:hint]
    else:
        found = [(k, _LOGGED_IN.match(_clean(lines[k]))) for k in range(top + 1, hint)]
        found = [(k, m) for k, m in found if m]
        if len(found) != 1:
            return None
        k, m = found[0]
        stage, shown_as, email, body, account = ACCOUNT, m.group(1), m.group(2), lines[k + 1:hint], lines[k]
        between = [ln for ln in lines[top + 1:k] if _clean(ln)]
        began = [(ln, _STARTED_AS.match(_clean(ln))) for ln in between]
        began = [(ln, b.group(1).strip()) for ln, b in began if b]
        if len(between) > 1 or (between and len(began) != 1):
            return None  # only the one "Started as" line may stand between the title and "Logged in as": a wrapped line does
        started_line, started = began[0] if began else ("", "")
    if not _EMAIL.fullmatch(email):
        return None
    if copy and top + 1 < hint and _clean(lines[top + 1]):
        return None  # a second screen's title is followed by a blank line: anything else is its wrapped end
    rows = [(i, *_row(ln)) for i, ln in enumerate(body) if _clean(ln)]
    if stage in SECOND:
        # The second screens' rows are the block under their body text.
        rows = rows[-len(COPY_ROWS):]
        if sorted(r[2] for r in rows) != sorted(COPY_ROWS):
            return None
    if any(b[0] - a[0] != 1 for a, b in zip(rows, rows[1:])):
        return None
    drawn = [body[r[0]] for r in rows]
    if stage == ACCOUNT:
        rows, drawn = _unwrapped(rows, drawn, dont_ask_label(started, shown_as) if started else "")
        if sorted(r[2] for r in rows) not in [sorted(known) for known in account_rows(shown_as, started)]:
            return None
    marked = [n for n, r in enumerate(rows) if r[1]]
    return Dialog(stage, email, tuple(r[2] for r in rows), marked[0] if len(marked) == 1 else None,
                  tuple(drawn), lines[top], account, shown_as, started, started_line)


def shown(text: Optional[str]) -> bool:
    """Either screen is on `text`, parsed or not: a caller about to press Escape must not."""
    return bool(SIGNATURE.search(_SGR.sub("", text or "")))


def draws_dont_ask(d: Dialog) -> bool:
    return bool(d.started) and dont_ask_label(d.started, d.shown) in d.rows


def picks_dont_ask(d: Dialog) -> bool:
    """Whether an answer may choose the "don't ask again" row: drawn whole (a wrapped one gets no Enter), and no
    organisation: the screen it opens may not name one, so there it could not be confirmed."""
    return draws_dont_ask(d) and org_of(d) == "" and bool(d.lines[d.rows.index(dont_ask_label(d.started, d.shown))])


def target_label(d: Dialog, dont_ask: Optional[bool] = None) -> str:
    """The row the answer chooses: a second screen's Continue; on ACCOUNT the copy row, or "don't ask
    again" when `picks_dont_ask` and `dont_ask` (default CHOOSE_DONT_ASK_AGAIN) is on."""
    if d.stage in SECOND:
        return CONTINUE
    want = CHOOSE_DONT_ASK_AGAIN if dont_ask is None else dont_ask
    return dont_ask_label(d.started, d.shown) if want and picks_dont_ask(d) else copy_label(d.shown)


def ends_dialog(d: Dialog, t: int) -> bool:
    """Whether choosing row `t` may close the dialog (a second screen's Continue, or "don't ask again" on a
    build that asks nothing after it), rather than open the next screen."""
    return d.stage in SECOND or asks_again(d, t)


def asks_again(d: Dialog, t: int) -> bool:
    return bool(d.started) and d.rows[t] == dont_ask_label(d.started, d.shown)


def next_stage(d: Dialog, t: int) -> str:
    """The screen choosing row `t` of the first screen opens."""
    return CONTINUE_AS if asks_again(d, t) else COPY


def target(d: Dialog, dont_ask: Optional[bool] = None) -> Optional[int]:
    want = target_label(d, dont_ask)
    hits = [i for i, r in enumerate(d.rows) if r == want]
    return hits[0] if len(hits) == 1 else None


def moves(d: Dialog, dont_ask: Optional[bool] = None) -> list:
    """The arrow keys that take the selection from its row to the target row, from the rows read."""
    t = target(d, dont_ask)
    if t is None or d.caret is None:
        return []
    return ["Down" if t > d.caret else "Up"] * abs(t - d.caret)


# Characters tmux's format parser or this ERE escaping cannot carry exactly: such a row is refused.
_UNCARRIED = re.compile(r"[#{}\\\x00-\x1f\x7f]")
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
    this screen still drawn (its exact title row; on ACCOUNT also its exact "Started as" and "Logged in
    as" rows, so the account copied from and the one copied to are both the ones verified)."""
    if not re.fullmatch(r"%\d+", pane.pane_id) or not _COMMAND.fullmatch(pane.command or ""):
        return None
    if d.stage == ACCOUNT and not d.started_line:
        return None
    drawn = [exact_row(d.title)] + ([exact_row(d.started_line), exact_row(d.account)] if d.stage == ACCOUNT else [])
    return _all(["#{==:#{pane_id},%s}" % pane.pane_id, "#{==:#{pane_pid},%d}" % int(pane.pid),
                 "#{==:#{pane_current_command},%s}" % pane.command, ACCOUNT_SCREEN_SHOWN]
                + ["#{!=:%s,0}" % r if r else None for r in drawn])


def nothing_drawn_since(pane: Pane) -> Optional[str]:
    """tmux cannot ask what stands under a row, so Enter requires the cursor, the scrolled-off lines and the
    size the capture had. None (no key) when the capture did not carry them."""
    if pane.drawn is None:
        return None
    return _all(["#{==:#{%s},%d}" % (name, int(v)) for name, v in zip(DRAWN, pane.drawn)])


def enter_fence(pane: Pane, d: Dialog, t: int) -> Optional[str]:
    """screen_fence, the selected row exactly as drawn, and nothing drawn since `pane` was captured."""
    row = exact_row(d.lines[t])
    return _all([screen_fence(pane, d), "#{!=:%s,0}" % row if row else None, nothing_drawn_since(pane)])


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
           account: Account, *, dont_ask: Optional[bool] = None, sleep: Callable[[float], None] = time.sleep,
           clock: Callable[[], float] = time.monotonic, settle_s: float = SETTLE_S, wait_s: float = WAIT_S,
           lone_second: bool = False, trace: Optional[list] = None) -> str:
    """Continue the session on `account`, through both screens: every screen read must name exactly that
    account and organisation (`matches`) and the same one as drawn as the first. The first screen's "don't
    ask again" row is chosen as `picks_dont_ask` says unless `dont_ask` is False (the copy row). `read()`
    is (text, Pane) from one capture; `send(pane, predicate, key, answer)` sends `key` to that pane only
    while the tmux server finds `predicate` true ("sent", "not-sent", "unknown"). ANSWERED only once the
    second screen was answered and a readable capture of the same pane incarnation then shows neither
    screen. Else NOT_SHOWN, MISMATCH, UNVERIFIED (no Enter: the selection, or a fence, could not be had)
    or UNCONFIRMED (a capture could not be read or parsed, the pane changed, or the screen did not move on
    as it must); no further key.

    Only the uninterrupted flow is automated: this one call reads the first screen and verifies it against
    `account`, its first Enter is confirmed sent, and within `wait_s` every capture is the same pane
    incarnation until the second screen it led to is drawn. The second screens name no start account, so
    one met on its own (read first, or after a first Enter not confirmed sent) gets no key unless the
    caller says it belongs to a flow this seat has open (`lone_second`, see `open_flow`): then it is
    answered with the same checks. `trace` collects why an answer stopped short, for the log."""
    def why(code: str) -> None:
        if trace is not None:
            trace.append(code)
    seen, d, origin = look(read)
    if seen != DIALOG:
        why("not-drawn" if seen == GONE else "unreadable")
        return NOT_SHOWN if seen == GONE else UNCONFIRMED
    if d.stage in SECOND and not lone_second:
        why("second-screen-alone")
        return UNVERIFIED
    first = None
    while True:
        if not matches(d, account) or (first is not None and not same_account(d, first)):
            why("other-account")
            return MISMATCH
        first = first or d
        t = target(d, dont_ask)
        fence = screen_fence(origin, d)
        if t is None or d.caret is None or fence is None:
            why("no-target-row" if t is None else "no-selection-drawn" if d.caret is None else "no-exact-row-for-the-fence")
            return UNVERIFIED
        for key in moves(d, dont_ask):
            sent = send(origin, fence, key, False) if key in MOVE_KEYS else "not-sent"
            if sent != "sent":
                why(f"move-{sent}")
                return UNVERIFIED if sent == "not-sent" else UNCONFIRMED
        if d.caret != t:
            sleep(settle_s)
        # The selection is read again until it stands on the target row: a redraw may take a few reads.
        polls = 0
        while True:
            seen, now, pane = look(read)
            if seen != DIALOG or pane != origin:
                why("changed-after-moves")
                return UNCONFIRMED
            if now.caret == t or polls >= SELECT_POLLS:
                break
            polls += 1
            sleep(settle_s)
        if now.stage != d.stage or now.rows != d.rows or now.shown != d.shown \
                or now.started_line != d.started_line or not matches(now, account) or now.caret != t:
            why("screen-differs-after-moves:" + ("selection" if now.caret != t else "rows-or-account"))
            return UNVERIFIED
        fence = enter_fence(pane, now, t)
        if fence is None:
            why("no-exact-row-for-enter")
            return UNVERIFIED
        sent = send(origin, fence, "Enter", True)
        if sent != "sent":
            why(f"enter-{sent}")
            return UNVERIFIED if sent == "not-sent" else UNCONFIRMED
        if d.stage not in SECOND:
            why(FIRST_ANSWERED)
        end = clock() + wait_s
        while True:
            sleep(settle_s)
            seen, nxt, pane = look(read)
            if seen == UNREAD or pane != origin:
                why("unreadable-after-enter")
                return UNCONFIRMED
            if seen == GONE:
                if not ends_dialog(d, t):
                    why("gone-before-the-second-screen")
                return ANSWERED if ends_dialog(d, t) else UNCONFIRMED
            if nxt.stage != d.stage:
                break
            if clock() >= end:
                why("screen-did-not-move-on")
                return UNCONFIRMED
        if not (d.stage == ACCOUNT and nxt.stage == next_stage(d, t)):
            why("unexpected-next-screen")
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
         now: Optional[float] = None, detail: str = "") -> dict:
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
                                 "outcome": outcome, "by": by, "switch": ref,
                                 **({"detail": detail[:200]} if detail else {})}, ensure_ascii=False) + "\n")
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


FLOW = "flow-open"
#: A flow ends when its second screen is answered, when its seat shows a first screen the switch does not
#: cover, when the pane's process changes, and in any case after this long.
FLOW_TTL_S = 900.0


def _flows(entry: dict) -> dict:
    got = entry.get("flow")
    return {k: v for k, v in got.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(got, dict) else {}


def _edit_flow(workspace: Path, ref: str, seat: str, flow: Optional[dict], now: float) -> bool:
    from local_record import write_whole
    try:
        with _lock(workspace):
            switches = _read(workspace)
            entry = dict(switches.get(ref) or {"at": int(now)})
            flows = _flows(entry)
            if flow is None:
                flows.pop(seat, None)
            else:
                flows[seat] = flow
            entry["flow"] = dict(sorted(flows.items())[:SEATS_MAX])
            switches[ref] = entry
            kept = sorted(switches.items(), key=lambda kv: kv[1].get("at") or 0)[-MAX_SWITCHES:]
            write_whole(_record_path(workspace), {"v": 1, "switches": dict(kept)})
        return True
    except (OSError, ValueError):
        return False


def open_flow(workspace: Path, ref: str, seat: str, now: Optional[float] = None, pane: str = "") -> bool:
    """Keep that `seat` has a first screen under switch `ref` that the switch's own consent covers (the
    monitor verified it, or the owner answered its card): its second screen may then be answered, once, by
    whoever finds it in the same pane process within FLOW_TTL_S, also after a monitor restart. True when kept."""
    if not ref or not seat:
        return False
    now = time.time() if now is None else now
    return _edit_flow(workspace, ref, seat, {"at": now, "pane": str(pane or "")}, now)


def close_flow(workspace: Path, ref: str, seat: str, now: Optional[float] = None) -> bool:
    """End `seat`'s flow under `ref`: a later second screen there is the owner's to answer."""
    if not ref or not seat:
        return False
    if not flow_open(workspace, ref, seat, now=now, ignore_pane=True):
        return True
    return _edit_flow(workspace, ref, seat, None, time.time() if now is None else now)


def flow_open(workspace: Path, ref: str, seat: str, pane: str = "", now: Optional[float] = None,
              ignore_pane: bool = False) -> bool:
    """Whether `open_flow` kept `seat` under `ref`, within FLOW_TTL_S, for this pane process (`pane`, as
    given at the open: one that was not known then, or is not known now, ties it to nothing)."""
    got = _flows((_read(workspace).get(ref) or {})).get(seat) if ref else None
    if not got:
        return False
    now = time.time() if now is None else now
    at = got.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not -60.0 <= now - at <= FLOW_TTL_S:
        return False
    kept = str(got.get("pane") or "")
    return ignore_pane or not (kept and pane) or kept == pane


def answer_and_close(workspace: Path, ref: str, seat: str, run: Callable[[], str], *, second: bool,
                     owner: bool = False, pane: str = "", now: Optional[float] = None,
                     trace_of: Optional[Callable[[], list]] = None) -> Optional[str]:
    """The one place a Continue is pressed for a screen the owner's yes covers: it runs `run()` (the verified
    answer) and ends the seat's flow with it, whichever way it went; an outcome not known (UNCONFIRMED)
    ends it too, and the owner is asked. The yes is kept only for a seat parked on a second screen on which
    no Continue was pressed (UNVERIFIED or MISMATCH there: a retry may follow, in the same pane). A first
    screen, or the owner's tap (`owner`), opens the flow for the duration of the call; a second screen met on
    its own needs a flow already open for this pane, else None (nothing was pressed)."""
    now = time.time() if now is None else now
    if second and not owner and not flow_open(workspace, ref, seat, pane=pane, now=now):
        return None
    if not second or owner:
        open_flow(workspace, ref, seat, now=now, pane=pane)
    try:
        got = run()
    except BaseException:
        close_flow(workspace, ref, seat, now=now)
        raise
    parked = second or FIRST_ANSWERED in (trace_of() if trace_of else [])
    if not (parked and got in (UNVERIFIED, MISMATCH)):
        close_flow(workspace, ref, seat, now=now)
    return got


def card_guard(session: str, ref: Optional[str]) -> str:
    """One card per seat per switch: the guard a KIND card carries."""
    return f"{KIND}:{session}:{ref or 'none'}"
