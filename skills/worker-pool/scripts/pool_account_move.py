#!/usr/bin/env python3
"""Move every Claude session on the core's sign-in folder onto the account that folder is signed in to now.

Claude Code picks up a sign-in made by another session on the same folder by itself, on its next
request, unless the folder holds a stored sign-in file (`.credentials.json`). One pass compares, for the
core and each Claude worker that launched from the core's folder, the account it was launched with
(core_limit_hold's launch record) with the folder's account now. Codex workers and workers on a folder
of their own are never touched.

With no stored sign-in file, nothing is restarted. A worker parked at its usage limit has its automatic
continue stopped by the change, so it is sent one "continue" through the pool's guarded sender, once per
worker and account, and once more when nobody saw it taken and the worker still stands there; one on Claude Code's usage-limit menu, which takes no typed line, has the menu closed
with Escape first (only within a fresh switch: the switch is the owner's answer to that limit). An idle or
busy worker uses the new account from its next request.

With that file in the folder, sessions keep the old sign-in, so the pass falls back to restarting: a
worker on the old account moves (the pool's own `retry --account-move safe`, the same conversation
resumed) only at a safe moment: parked at a usage limit, or idle at its prompt with no background work.
A busy one, or one with background work (shells, monitors, agents), waits and is looked at again on the
next pass; the card offers "Move now" for it, the owner's choice to end that work. The file is only
checked for; it is never opened, moved or removed. The core is never restarted here.

One HITL card per new account names every session; each change is a new revision of that one card,
which the projector edits in place. Nothing says a session is on the new account before its launch
record says so.

    python3 pool_account_move.py [--workspace WS] [--repo REPO] pass
    python3 pool_account_move.py [--workspace WS] [--repo REPO] follow [--for S] [--every S]

`pass` runs once (the pool's sweep runs it every tick); `follow` repeats it until no card is open or the
time is up (the account card starts it after a switch). One JSON line; digests only, never an address.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _p in (str(_HERE), str(_REPO / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pool_remedy as rem  # noqa: E402

sup, wi, wc, ps = rem.sup, rem.wi, rem.wc, rem.ps

SOURCE = "account-move"
CHECK, MOVE = "check", "move_now:"
# A move asked for is not asked again this soon (the restart and its launch record take that long).
MOVE_AGAIN_S = 600.0
MOVE_TRIES = 3
WAIT_REMIND_S = 30 * 60.0
CARD_GIVE_UP_S = 24 * 3600.0
# The card's own deadline is this much later, so this script's pass closes it first, in its own words.
CARD_DEADLINE_GRACE_S = 600.0
FOLLOW_FOR_S, FOLLOW_EVERY_S = 45 * 60.0, 60.0
LABEL_MAX = 40
# How long the pane gets to redraw after the Escape that closes the limit menu.
MENU_SETTLE_S = 1.0

ON_NEW, MOVING, OLD, UNKNOWN, NOT_RUNNING, FAILED = "on-new", "moving", "old", "unknown", "not-running", "failed"
# Adoption: a session picks the new sign-in up by itself (ADOPTING), or was sent continue (CONTINUED).
ADOPTING, CONTINUED, STOPPED = "adopting", "continued", "stopped"
UNCONFIRMED, MENU, WENT_ON = "unconfirmed", "menu", "went-on"
# What `stopped` says of a session at its limit with our own word still in its input box: its monitor takes it out.
LEFT = "left"
# Where a session that stood at its limit is now (whereabouts). Only GOING ends what the card tracks of it; STOOD is the
# row of one that is none of GOING and AT_LIMIT, with the reason as its detail.
GOING, AT_LIMIT, DRAFT, SIGNED_OUT, CLOSED, NO_PROMPT, GONE = (
    "going", "at-limit", "draft", "signed-out", "closed", "no-prompt", "gone")
STOOD, CORE = "stood", "core"
CORE_SESSION = "sutando-core"
NOT_TAKEN, BELOW = (sup.pane_gate.EXIT_STATUS[n] for n in (10, 11))
ADOPT, RESTART = "adopt", "restart"
CONTINUE_LINE = "continue"
CONTINUE_FILE = "account-move-continue.json"  # core_limit_hold.SEAT_CONTINUE_FILE
ADOPTED_FILE = "account-move-adopted.json"
FALLBACK_WHY = ("A stored sign-in file stops sessions picking up the new account by themselves; "
                "they restart instead.")
BUSY, BACKGROUND, DIALOG, UNREAD = "busy", "background", "dialog", "unread"
WAITING = (BUSY, BACKGROUND, DIALOG, UNREAD)
_BACKGROUND = sup.BACKGROUND_COUNT


def background_work(plain: str, own_watcher: bool = False) -> str:
    """What the pane's footer says runs in the background ("2 shells, 1 agent"), "" for nothing.
    Only the lines below the last prompt row are read, so the conversation above never counts.
    `own_watcher`: one monitor is the seat's own task watcher, which a restart starts again."""
    rows = wc.footer(plain)
    found = []
    for n, what in _BACKGROUND.findall(rows):
        n = int(n)
        if own_watcher and what.startswith("monitor"):
            n, own_watcher = n - 1, False
            what = "monitor" if n == 1 else "monitors"
        if n > 0:
            found.append(f"{n} {what}")
    if not found and wc.BACKGROUND_AGENT_ROW.search(rows):
        found = ["an agent"]
    return ", ".join(found)


def _monitors(plain: str) -> bool:
    return bool(re.search(r"\b[1-9]\d*\s+monitors?\b", plain))


def parked(text: str) -> bool:
    """The pane waits on a usage limit and nothing else: the wait banner, or the CLI's limit menu."""
    gate = sup.pane_gate
    plain = sup.plain_text(text) if text else ""
    return bool(text.strip()) and not sup.cw.frame_working(plain) and (
        gate.limit_holds(text, gate.CLAUDE) or gate.is_usage_limit("selection", plain))


def stopped_at_limit(text: str) -> str:
    """"limit" on the wait banner alone at an empty composer; "menu" on Claude Code's usage-limit menu,
    which takes no typed line; "login" on the CLI's stopped-continue line (pane_gate.stopped_by_sign_in);
    "" otherwise."""
    gate = sup.pane_gate
    if not text or not text.strip():
        return ""
    if gate.limit_holds(text, gate.CLAUDE):
        return "limit"
    if parked(text):
        return "menu"
    return "login" if gate.stopped_by_sign_in(text, gate.CLAUDE) else ""


def stored_signin(folder) -> bool:
    """Whether `folder` holds a stored sign-in file (core_limit_hold.stored_signin: existence only)."""
    import core_limit_hold as clh
    return clh.stored_signin(folder)


def adopts(folder) -> bool:
    """Whether sessions on `folder` pick a new sign-in up by themselves: a known folder with no stored
    sign-in file."""
    return bool(folder) and not stored_signin(folder)


def signin_folder(workspace, wid: str):
    """The folder worker `wid`'s run signs in from: its launch record's, else the core's when it has
    none of its own, else its own."""
    import core_limit_hold as clh
    import worker_claude_folder
    session = wi.tmux_session_name(wid)
    core = clh.launch_config_dir()
    try:
        own = worker_claude_folder.folder(core, wid) if core else None
    except ValueError:
        own = None
    return clh.launch_folder(workspace, session) or (str(own) if own and own.is_dir() else core)


@contextlib.contextmanager
def _seat_lock(workspace, name: str):
    path = Path(workspace) / "state" / f".{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def continued_for(workspace, wid: str) -> dict:
    """The record of the continue sent to `wid`, {} when none."""
    import core_limit_hold as clh
    try:
        name = clh._seat_file(CONTINUE_FILE, wi.tmux_session_name(wid))
        data = json.loads(clh.status_read_path(name, Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# The fenced key sender's exits that mean no key was sent (sent: 0; any other exit may have sent it).
ESCAPE_NOT_SENT = (1, 2, 75)
ESCAPED, ESCAPE_UNKNOWN = "escaped", "escape-unknown"
_SCREEN = "#{pane_id} #{pane_pid} #{cursor_x} #{cursor_y} #{history_size}"
_MENU_ROW = re.compile(r"^\s*(?:❯\s*)?\d+\.\s")
_MENU_CARET = re.compile(r"^\s*❯\s*\d+\.\s")
# tmux's search for the CLI's turn-in-flight line anywhere on the screen: its verb ends in "…" before the
# time; finished output with a time ("test_a passed (12s)") has none and is not a running turn.
_WORKING_ROW = "#{C/ri:esc to interrupt|… \\([0-9]+[smh]}"
# A line of rule characters alone: the top edge of the CLI's dialog panel, above which is transcript.
_PANEL_RULE = re.compile(r"^[\s▔─]+$")
# The panel's last line, its key hint: what is drawn under it (an input box, a status line) is not the menu's.
_KEY_HINT = re.compile(r"\besc to \w+", re.I)


def _row_search(row: str) -> str:
    """tmux's `#{C/r:…}` for one whole screen row reading exactly `row`: letters, digits and spaces
    literal, any other character as `.` (a run of non-ASCII as `[^ ]+`), so no format syntax is needed."""
    body = re.sub(r"[^\x00-\x7f]+", "\x00", row.rstrip())
    body = "".join(c if c.isalnum() or c == " " else "[^ ]+" if c == "\x00" else "." for c in body)
    return "#{C/r:^%s *$}" % body


def _menu_span(lines: list):
    """(first, last) index of the live menu's rows in `lines`, None when there is no such menu."""
    end = max((i for i, ln in enumerate(lines) if _MENU_ROW.match(ln)), default=None)
    if end is None:
        return None
    start = end
    while start > 0 and _MENU_ROW.match(lines[start - 1]):
        start -= 1
    rows = lines[start:end + 1]
    return (start, end) if len(rows) > 1 and any(_MENU_CARET.match(r) for r in rows) else None


def menu_rows(text: str) -> list:
    """The live menu's own rows on a capture: its last run of numbered rows, the caret on one;
    [] when there is no such run of two or more."""
    lines = sup.plain_text(text or "").splitlines()
    span = _menu_span(lines)
    return lines[span[0]:span[1] + 1] if span else []


BLANK_TOLERANCE, SPACED_LINES = 2, 3


def _spaced(lines: list, start: int, step: int, hint: bool) -> list:
    """The panel lines on the far side of up to BLANK_TOLERANCE blank lines from index `start`, walking by
    `step` (-1 up, +1 down): a heading above, or down to the key hint. Stops at the panel's rule or the end;
    at most SPACED_LINES lines, in screen order. [] when nothing is there."""
    i, blanks = start, 0
    while 0 <= i < len(lines) and not lines[i].strip():
        blanks += 1
        i += step
        if blanks > BLANK_TOLERANCE:
            return []
    got = []
    while 0 <= i < len(lines) and lines[i].strip() and not _PANEL_RULE.match(lines[i]) and len(got) < SPACED_LINES:
        got.append(lines[i])
        if hint and _KEY_HINT.search(lines[i]):
            break
        i += step
    return got[::-1] if step < 0 else got


def menu_context(text: str) -> list:
    """The menu panel's own lines around the live menu: up to a blank line or the panel's top rule (left
    out), its heading; down to its key hint, a blank line or a rule. Where blank lines (up to two) separate
    the rows from the heading, or from the key hint, the lines beyond them are the panel's too (at most
    three each). [] when there is no live menu."""
    lines = sup.plain_text(text or "").splitlines()
    span = _menu_span(lines)
    if not span:
        return []
    first, last = span
    while first > 0 and lines[first - 1].strip() and not _PANEL_RULE.match(lines[first - 1]):
        first -= 1
    while last + 1 < len(lines) and lines[last + 1].strip() and not _PANEL_RULE.match(lines[last + 1]):
        last += 1
        if _KEY_HINT.search(lines[last]):
            break
    above, below = lines[first:span[0]], lines[span[1] + 1:last + 1]
    if not above:
        above = _spaced(lines, first - 1, -1, False)
    if not any(_KEY_HINT.search(ln) for ln in below):
        below = below + _spaced(lines, last + 1, 1, True)
    return above + below


def _screen(socket, session: str, runner, searches=()) -> list:
    """The pane's id, process, cursor and history size, then the screen line each of `searches` (tmux
    `#{C…}` terms) first matches (0: none), as tmux reads them; [] when unread."""
    try:
        done = runner(["tmux", "-S", str(socket), "display-message", "-p", "-t", f"={session}:0",
                       " ".join([_SCREEN, *searches])], capture_output=True, text=True, timeout=10)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    parts = (done.stdout or "").split() if done.returncode == 0 else []
    return parts if len(parts) == 5 + len(searches) and parts[0].startswith("%") and \
        all(x.isdigit() for x in parts[1:]) else []


_HEADING_OK = re.compile(r"What do you want to do\?|❯ /rate-limit-options")
_HINT_OK = re.compile(r"enter to confirm · esc to cancel", re.I | re.ASCII)  # drawn in both cases; no lookalikes


def _not_this_menu(text: str, rows: list, around: list) -> str:
    """Why the pane is not the limit menu holding the input, "" when it is: below its rows only blank lines and
    its key hint (an input box, a spinner or a footer there means the rows are a quote); a heading drawn
    above the rows must be exactly one this menu draws (the rows alone count only when none is drawn)."""
    lines = sup.plain_text(text or "").splitlines()
    end = (_menu_span(lines) or (0, len(lines)))[1]
    tail = [ln for ln in lines[end + 1:] if ln.strip()]
    if any(not _HINT_OK.fullmatch(ln.strip()) for ln in tail):
        return "something is drawn below the menu besides its own key hint"
    above = [ln for ln in around if ln not in tail and ln.strip() and not _KEY_HINT.search(ln)]
    if above and not _HEADING_OK.fullmatch(above[-1].strip()):
        return "the heading drawn above the menu is not its own"
    return ""


def _undrawn(rows: list, around: list, seen: list) -> str:
    """Why the fence cannot be built from the lines tmux found (`seen`), "" when it can; names no screen text."""
    if not rows:
        return "the menu was gone when it was read again"
    if not seen:
        return "tmux could not read the pane"
    missing = [i for i, at in enumerate(seen[5:-1]) if at == "0"]
    if missing:
        n = len(rows)
        what = f"choice {missing[0] + 1}" if missing[0] < n else f"line {missing[0] - n + 1} around the menu"
        return f"{what} is not drawn as one screen row"
    return "a running turn's line is on the screen" if seen[-1] != "0" else ""


def send_menu_escape(socket, session: str, runner=subprocess.run) -> tuple:
    """One Escape (cancel: no option chosen) to a pane read on the usage-limit menu just before the send.
    It goes through the fenced key sender, and the tmux server sends it only while each row of that menu,
    its heading and its key hint are still drawn on their lines, no turn-in-flight line is drawn, and the
    pane's process, cursor and history size are as read, checked in the same server command as the key.
    ("sent", ""), ("not-sent", why) (no key left this computer) or ("unknown", "")."""
    import tmux_pane_keys
    text = capture(socket, session, runner)
    rows = menu_rows(text) if stopped_at_limit(text) == "menu" else []
    around = menu_context(text) if rows else []
    other = _not_this_menu(text, rows, around) if rows else ""
    if other:
        return "not-sent", other
    searches = [*map(_row_search, rows + around), _WORKING_ROW]
    seen = _screen(socket, session, runner, searches) if rows else []
    # Every row read must be drawn now (an absent one is no condition); the rows alone name the limit menu,
    # and Escape on it only cancels.
    why = _undrawn(rows, around, seen)
    if why:
        return "not-sent", why
    pane = seen[0]
    terms = ["#{==:#{%s},%s}" % pair for pair in zip(("pane_pid", "cursor_x", "cursor_y", "history_size"), seen[1:5])]
    terms += ["#{==:%s,%s}" % pair for pair in zip(searches, seen[5:])]
    fence = terms[-1]
    for term in reversed(terms[:-1]):
        fence = "#{&&:%s,%s}" % (term, fence)
    try:
        done = runner(tmux_pane_keys.fence_keys_argv(socket, pane, fence, "Escape"), capture_output=True,
                      text=True, timeout=tmux_pane_keys.TIMEOUT_S)
    except (OSError, ValueError):
        return "not-sent", "the key sender could not be run"
    except subprocess.TimeoutExpired:
        return "unknown", ""
    if done.returncode in ESCAPE_NOT_SENT:
        return "not-sent", f"the key sender withheld it (exit {done.returncode})"
    return ("sent" if done.returncode == 0 else "unknown"), ""


LOOKS, LOOK_GAP_S = 4, 5.0
#: What a failed Escape says about the screen being read, not about the menu: read the screen again.
RE_READ_WHYS = ("tmux could not read the pane", "is not drawn as one screen row")


def _look(workspace, wid, socket, session, runner, sleep) -> str:
    """`stopped_at_limit` of the pane; a seat the monitor holds at its limit that the reader does not
    recognise is read again, LOOKS times LOOK_GAP_S apart (a screen redrawing, as in the account answer)."""
    import core_limit_hold as clh
    how = stopped_at_limit(capture(socket, session, runner))
    for _ in range(LOOKS - 1):
        if how or not clh.active_hold(Path(workspace), time.time(), wi.tmux_session_name(wid)):
            break
        sleep(LOOK_GAP_S)
        how = stopped_at_limit(capture(socket, session, runner))
    return how


def escape_menu(socket, session, runner, sleep) -> tuple:
    """send_menu_escape, tried again (LOOKS times, LOOK_GAP_S apart) while it refused because the screen could
    not be read whole, not because of what it shows."""
    for look in range(LOOKS):
        sent, why = send_menu_escape(socket, session, runner)
        if sent != "not-sent" or look == LOOKS - 1 or not any(w in why for w in RE_READ_WHYS):
            break
        sleep(LOOK_GAP_S)
    return sent, why


def continue_parked(workspace, repo, wid: str, key: str, *, runner=subprocess.run, now=None,
                    fresh: bool = True, sleep=time.sleep) -> dict:
    """Type "continue" into worker `wid`'s pane, stopped at its usage limit, at most once for switch `key`
    (core_limit_hold.observe_switch), through the pool's guarded sender (refused on a typed draft; on the
    wait banner, also once the pane no longer waits on the limit). A banner alone counts only while the
    switch is `fresh`; the CLI's stopped-continue line always. The limit menu takes no typed line: while
    the switch is `fresh` it gets at most one Escape for the switch (send_menu_escape), and continue
    follows only once the pane shows the limit at its prompt; else it is left ("menu").
    {"result": sent|unknown|already|menu|not-stopped|refused}: "unknown" (keys may have reached the pane)
    keeps its claim and is typed once more at most (core_limit_hold.continue_again); "menu" says `why` when the Escape was tried and not sent."""
    import core_limit_hold as clh
    if not key:
        return {"result": "refused", "why": "the account could not be read"}
    name = clh._seat_file(CONTINUE_FILE, wi.tmux_session_name(wid))
    with _seat_lock(workspace, name):
        record = continued_for(workspace, wid)
        escaped = record.get("key") == key and record.get("state") in (ESCAPED, ESCAPE_UNKNOWN)
        same = record.get("key") == key and not escaped
        already = {"result": "already", "state": record.get("state") or "sent"}
        at = time.time() if now is None else now
        if same and not clh.continue_again(record, at, stopped_line=True):
            return already
        if rem.suspension(workspace) or sup.is_paused(workspace, wid):
            return {"result": "refused", "why": "the pool is suspended or the worker is stopped"}
        socket, session = sup._open_tmux(workspace, wid)
        if not socket:
            return {"result": "refused", "why": "it has no open run"}
        how = _look(workspace, wid, socket, session, runner, sleep)
        if escaped and how not in ("limit", "login"):  # its one Escape is spent: never another key here
            return {"result": "menu"} if how == "menu" else {"result": "already", "state": record["state"]}
        if same and (how not in ("limit", "login") or not clh.continue_again(record, at, how == "login")):
            return already
        if not escaped and (not how or (how == "limit" and not fresh)):
            return {"result": "not-stopped"}
        if how == "menu" and not fresh:
            return {"result": "menu"}
        before = continued_for(workspace, wid)
        try:  # claimed before the send, so a record that cannot be kept never lets it go twice
            clh.write_status(name, {"key": key, "at": at, "state": "claimed", **({"again": True} if same else {})},
                             workspace=Path(workspace))
        except (OSError, ValueError):
            return {"result": "refused", "why": "its record could not be written"}
        if how == "menu":
            sent, why = escape_menu(socket, session, runner, sleep)
            if sent == "not-sent":  # no key left this computer: the claim goes back
                try:
                    clh.write_status(name, before, workspace=Path(workspace))
                except (OSError, ValueError):
                    pass
                return {"result": "menu", "why": why}
            before = {**continued_for(workspace, wid), "state": ESCAPED if sent == "sent" else ESCAPE_UNKNOWN}
            try:  # the Escape is spent whatever the screen shows next: a slow redraw is not a lost key
                clh.write_status(name, before, workspace=Path(workspace))
            except (OSError, ValueError):
                pass
            sleep(MENU_SETTLE_S)
            how = stopped_at_limit(capture(socket, session, runner))
            if how not in ("limit", "login"):
                return {"result": "menu"} if how == "menu" else \
                    {"result": "unknown", "why": "the usage-limit menu closed but its limit did not show"}
        gate = sup.pane_gate
        try:
            sent = gate.deliver(CONTINUE_LINE, session, "claude", socket_path=str(socket), refuse_if_pending=True,
                                require_stopped=True, runner=runner,
                                script=Path(repo) / "scripts" / "tmux-send-line.sh")
            verdict, why = gate.send_verdict(sent.code), sent.status
            if why == BELOW:
                why = f"{BELOW}: {sent.message.splitlines()[-1].split('not sent: ', 1)[-1]}" if sent.message else BELOW
        except subprocess.TimeoutExpired:
            verdict, why = "unknown", "the sender did not finish"
        except OSError:
            verdict, why = "refused", "the sender could not be run"
        if verdict != "refused":  # an outcome nobody confirmed keeps its claim and is never replayed
            try:
                clh.write_status(name, {**continued_for(workspace, wid), "state": verdict,
                                        **({"why": why} if verdict == "unknown" else {}),
                                        **({"removed": True} if why == NOT_TAKEN else {})}, workspace=Path(workspace))
            except (OSError, ValueError):
                pass
            return {"result": verdict, **({"why": why} if verdict == "unknown" else {})}
        try:  # refused: back to the record before this pass (a spent Escape stays spent)
            clh.write_status(name, before, workspace=Path(workspace))
        except (OSError, ValueError):
            pass
        return {"result": "refused", "why": why}


WATCHER_MAY_COUNT = "its task watcher may be one of them"


def watcher_is_monitor(workspace, wid: str, socket, session: str, runner=subprocess.run):
    """Whether this seat's task watcher runs under the Monitor tool: True when its launcher started
    it without the task-watch Mod (the session's SUTANDO_TASK_WATCH_MOD is set empty, so its boot
    starts the watcher as a Monitor) and a session-role watcher holds its inbox; False when the Mod
    hosts it, or no watcher holds it; None when either cannot be read."""
    try:
        done = runner(["tmux", "-S", str(socket), "show-environment", "-t", f"={session}",
                       "SUTANDO_TASK_WATCH_MOD"], capture_output=True, text=True, timeout=10)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    value = (done.stdout or "").strip() if done.returncode == 0 else None
    if value == "SUTANDO_TASK_WATCH_MOD=1":
        return False
    if value != "SUTANDO_TASK_WATCH_MOD=":
        return None
    return sup.session_watcher_holds(workspace, wid, runner=runner)


def unsafe(text: str, *, workspace=None, socket=None, session=None, watcher=None) -> tuple:
    """(why, detail): why this pane is not a safe moment to restart its session, ("", "") when it is.
    Safe is parked at a usage limit, or idle at the prompt, with nothing running in the background.
    `watcher()` says whether the seat's own task watcher is one of the footer's monitors."""
    if not text or not text.strip():
        return UNREAD, ""
    plain = sup.plain_text(text)
    if not parked(text):
        kind = sup.classify_pane_text(text, "claude", workspace=workspace, socket=socket, session=session)
        if kind == ps.PANE_WORKING or sup.cw.frame_working(plain):
            return BUSY, ""
        if kind not in (ps.PANE_IDLE, ps.PANE_BACKGROUND):
            return DIALOG, ""
    own = watcher() if watcher is not None and _monitors(plain) else False
    bg = background_work(plain, own_watcher=own is True)
    if bg and own is None:
        bg += f"; {WATCHER_MAY_COUNT}"
    return (BACKGROUND, bg) if bg else ("", "")


def _same(a, b) -> bool:
    return bool(a and b) and os.path.realpath(a) == os.path.realpath(b)


def shares_folder(workspace, wid: str, session: str) -> bool:
    """Whether the worker's run in `session` was launched from the core's Claude folder; a run with no
    launch record shares it unless the worker has a folder of its own."""
    import core_limit_hold as clh
    import worker_claude_folder
    core, launched = clh.launch_config_dir(), clh.launch_folder(workspace, session)
    if launched:
        return _same(launched, core)
    try:
        return bool(core) and not worker_claude_folder.folder(core, wid).is_dir()
    except ValueError:
        return False


def core_runs_claude() -> bool:
    try:
        from sutando_config import resolve_core_runtime
        return resolve_core_runtime() != "codex"
    except Exception:  # noqa: BLE001 - the launcher's default runtime
        return True


def capture(socket, session, runner) -> str:
    try:
        done = runner(["tmux", "-S", str(socket), "capture-pane", "-e", "-p", "-J", "-t", f"={session}:0"],
                      capture_output=True, text=True, timeout=10)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _workers(workspace) -> dict:
    roster = sup.pr.load_roster(workspace) or {}
    return {w: r for w, r in (roster.get("workers") or {}).items()
            if isinstance(r, dict) and w != sup.pr.CORE}


def _stopped(text: str) -> str:
    """stopped_at_limit, or LEFT while the input box holds our own word, which hides the limit from it."""
    gate = sup.pane_gate
    return stopped_at_limit(text) or (LEFT if gate.staged_stop_holds(text, gate.CLAUDE, CONTINUE_LINE) else "")


def whereabouts(text: str, state: str = "exists") -> str:
    """Where a session is by its tmux `state` and screen: GOING (a turn, or its prompt with no stop on it), AT_LIMIT,
    DRAFT (at its limit, a person's unsent words in the box), SIGNED_OUT, CLOSED, NO_PROMPT, DIALOG or UNREAD."""
    if state == "absent":
        return CLOSED
    if state != "exists" or not text or not text.strip():
        return UNREAD
    if _stopped(text):
        return AT_LIMIT
    gate = sup.pane_gate
    typed = gate.prompt_line(text, gate.CLAUDE)
    if typed is not None and typed.text and gate.staged_stop_holds(text, gate.CLAUDE, typed.text):
        return DRAFT
    kind = sup.classify_pane_text(text, "claude")
    if kind in (ps.PANE_WORKING, ps.PANE_BACKGROUND, ps.PANE_IDLE):
        return GOING
    if kind == ps.PANE_LOGGED_OUT or (kind == ps.PANE_GATE and gate.classify_pane(text, gate.CLAUDE).reason == "login"):
        return SIGNED_OUT
    return AT_LIMIT if kind == ps.PANE_LIMIT else NO_PROMPT if kind == ps.PANE_UNKNOWN else DIALOG


def look(workspace, to: str, runner=subprocess.run) -> dict:
    """{"core": status, "core_at": its launch time, "workers": {wid: {status, label, why, detail, stopped, where,
    launched_at}}} for the sessions on the core's folder (`stopped`: _stopped, `where`: whereabouts, `core_stopped` and
    `core_where` the core's). Read only."""
    import core_limit_hold as clh
    core = clh.running_account(workspace) or UNKNOWN if core_runs_claude() else None
    screen = capture(rem.sw.default_socket(), CORE_SESSION, runner) if core is not None else ""
    out = {"core": core if core in (None, UNKNOWN) else ON_NEW if core == to else OLD, "workers": {},
           "core_at": clh._launch_record(workspace).get("at"), "core_stopped": _stopped(screen),
           "core_below": (sup.pane_gate.unknown_below(screen, sup.pane_gate.CLAUDE) or "") if screen.strip() else "",
           "core_where": whereabouts(screen, "exists" if screen.strip() else rem.sw.session_state(
               CORE_SESSION, rem.sw.default_socket(), runner=runner)) if core is not None else ""}
    for wid, row in sorted(_workers(workspace).items()):
        if (row.get("runtime") or "claude") != "claude" or row.get("state") == "retired":
            continue
        socket, session = sup._open_tmux(workspace, wid)
        if not shares_folder(workspace, wid, session):
            continue
        entry = {"label": sup.pr.display_label(row, wid)[:LABEL_MAX], "why": "", "detail": "", "stopped": "",
                 "where": CLOSED, "launched_at": clh._launch_record(workspace, session).get("at")}
        launched = clh.running_account(workspace, session)
        state = rem.sw.session_state(session, socket, runner=runner) if socket else "absent"
        if sup.is_paused(workspace, wid) or state == "absent":
            entry["status"] = NOT_RUNNING
        elif not launched:
            entry["status"] = UNKNOWN
        elif launched == to:
            entry["status"] = ON_NEW
        elif state != "exists":  # tmux could not answer: it may be running, so it waits
            entry.update(status=OLD, why=UNREAD)
        else:
            entry["status"] = OLD
        if entry["status"] in (UNKNOWN, ON_NEW, OLD) and state == "exists":
            text = capture(socket, session, runner)
            entry["stopped"] = _stopped(text)
            entry["where"] = whereabouts(text)
            if entry["status"] == OLD:
                why, detail = unsafe(text, workspace=workspace, socket=socket, session=session,
                                     watcher=lambda: watcher_is_monitor(workspace, wid, socket, session, runner))
                entry.update(why=why, detail=detail)
        elif entry["status"] != NOT_RUNNING:
            entry["where"] = UNREAD
        out["workers"][wid] = entry
    return out


# ── the card ──────────────────────────────────────────────────────────────────────────────────────

def line(name: str, status: str, why: str = "", detail: str = "", note: str = "", mode: str = RESTART) -> str:
    text = _line(name, status, why, detail, mode)
    return f"{text} {note}" if note else text


# What the card says of a session that stood at its limit and was not seen to go on since.
STOOD_WORDS = {
    CLOSED: "closed while it stood at its limit; its work goes on only once it is started again",
    GONE: "stood at its limit and is no longer one of the sessions on this sign-in folder, so it was not seen to go on",
    SIGNED_OUT: "signed out while it stood at its limit; it goes on only once it is signed in again",
    NO_PROMPT: "stood at its limit, and its window no longer shows Claude Code (it may have ended there)",
    DRAFT: "stopped at its limit, with unsent words in its input box, which are left alone; it goes on once they are sent",
    AT_LIMIT: "restarted on the new account, and stopped at a usage limit",
    DIALOG: "stood at its limit, and its screen now asks something; it was not seen to go on yet",
    UNREAD: "stood at its limit, and its screen cannot be read now; it was not seen to go on yet"}


def _line(name: str, status: str, why: str, detail: str, mode: str = RESTART) -> str:
    if status == ON_NEW:
        return f"{name}: on the new account ✓"
    if status == ADOPTING:
        return f"{name}: will use the new account from its next request"
    if status == STOOD:
        return f"{name}: {STOOD_WORDS.get(detail, STOOD_WORDS[UNREAD])}"
    if status == WENT_ON:
        return f"{name}: was stopped at its limit and has gone on"
    if status == CONTINUED:
        return f"{name}: sent continue, and not seen to go on yet (was stopped at its limit)"
    if status == UNCONFIRMED and detail == NOT_TAKEN:
        return (f"{name}: still stopped at its limit; continue was typed, but its Enter was not taken, so it was "
                "removed again. It is typed once more; if this stays, send it a message to resume it")
    if status == UNCONFIRMED:
        return (f"{name}: still stopped at its limit; continue may not have gone through (the sender could "
                "not confirm it). It is typed once more at most; if this stays, send it a message to resume it")
    if status == MENU:
        return (f"{name}: on Claude Code's usage-limit menu, which takes no typed continue. Choose an option "
                "on its usage-limit card (or press Esc in its pane); it then uses the new account from its "
                "next request")
    if status == STOPPED and detail.startswith(BELOW):
        return f"{name}: stopped at its limit; continue is not typed while {detail[len(BELOW) + 2:] or 'a dialog stands below its box'}"
    if status == STOPPED:
        return f"{name}: stopped at its limit; continue not sent yet ({detail or 'its screen did not allow it'})"
    if status == MOVING:
        return f"{name}: restarting into the same conversation; still on the old account until it is back"
    if status == NOT_RUNNING:
        return f"{name}: not running; it signs in from the folder when it starts"
    if status == UNKNOWN and mode == ADOPT:
        return f"{name}: its account was not recorded at launch; it uses the folder's sign-in from its next request"
    if status == UNKNOWN:
        return f"{name}: its account was not recorded at launch; it moves at its next restart"
    if status == FAILED:
        return f"{name}: still on the old account; {MOVE_TRIES} restarts did not move it"
    if why == BUSY:
        return f"{name}: waiting (busy): still on the old account until its turn ends"
    if why == BACKGROUND:
        return (f"{name}: waiting (background work: {detail}): still on the old account. "
                "Move now ends that work.")
    if why in (DIALOG, UNREAD):
        return f"{name}: waiting (its screen shows something other than the prompt): still on the old account"
    return f"{name}: still on the old account until it restarts"


def render(state: dict) -> tuple:
    """(message, actions) of the card for `state` (the card's subject)."""
    mode = state.get("mode") or RESTART
    old_core = "will use the new account from its next request" if mode == ADOPT \
        else "still on the old account until it restarts"
    rows = [] if state.get("core") is None else [
        "The core: " + {ON_NEW: "on the new account ✓", UNKNOWN: "its account was not recorded at launch"}
        .get(state["core"], old_core)]
    if rows and state.get("core_stopped"):
        rows = [_line("The core", STOPPED, "", f"{BELOW}: {state['core_below']}") if state.get("core_below")
                and state["core_stopped"] != "menu" else "The core: stopped at its limit; its own monitor sends it continue"]
    elif rows and state.get("core_stood"):
        rows = [_line("The core", STOOD, "", state["core_stood"])]
    actions = []
    for wid, w in sorted(state["workers"].items(), key=lambda kv: kv[1]["label"]):
        rows.append(line(w["label"], w["status"], w.get("why", ""), w.get("detail", ""),
                         (state.get("notes") or {}).get(wid, ""), mode))
        if mode != ADOPT and offers_move_now(w):
            actions.append({"id": MOVE + wid, "label": f"Move {w['label']} now"[:LABEL_MAX + 9],
                            "kind": "confirmation"})
    now_on = f"now on {state['to_label']}" if state.get("to_label") else "now on another account"
    if mode == ADOPT:
        head = (f"The sign-in folder these sessions share is {now_on}. Each session picks it "
                "up by itself from its next request, with nothing restarted; one stopped at its usage limit "
                "is sent \"continue\" once.")
    else:
        head = (f"The sign-in folder these sessions share is {now_on}. " + FALLBACK_WHY + " A "
                "worker restarts by itself once its turn and background work have ended.")
    actions.append({"id": CHECK, "label": "Check again", "kind": "confirmation"})
    return head + "\n\n" + "\n".join(rows), actions


def offers_move_now(w: dict) -> bool:
    """Move now ends background work only: never a turn in flight or a dialog. A seat whose restarts
    failed while idle gets it too, since nothing runs there to end."""
    why = w.get("why", "")
    return w["status"] in (OLD, FAILED) and (why == BACKGROUND or (w["status"] == FAILED and not why))


def settled(state: dict) -> bool:
    return state.get("core") != OLD and all(w["status"] in (ON_NEW, NOT_RUNNING, UNKNOWN)
                                        for w in state["workers"].values())


def needs_owner(state: dict) -> bool:
    """Whether a session that adopts the new sign-in by itself is stuck where only the owner can help."""
    return any(w["status"] in (STOPPED, UNCONFIRMED, MENU) for w in state["workers"].values())


def _card(manager, to: str, switch=None):
    """(the open card for `to` (and for `switch` when given), the open cards for any other)."""
    mine, others = None, []
    for r in manager.active():
        if (r.subject or {}).get("source") == SOURCE:
            subj = r.subject or {}
            if subj.get("to") == to and subj.get("switch") == switch and mine is None:
                mine = r
            else:
                others.append(r)
    return mine, others


def _set(manager, req, message: str, actions: list, subject: dict, reopen: bool) -> None:
    """The card's new words and buttons as one revision (the projector edits its one message)."""
    from hitl.cards import as_action

    def patch(r):
        r.message, r.actions, r.subject = message, [as_action(a) for a in actions], subject
    if reopen:
        manager.reopen(req.id, patch)
    else:
        with manager.store.locked():
            cur = manager.get(req.id)
            if cur is not None and not cur.terminal:
                patch(cur)
                manager.store.save(cur)


def _withdraw(manager, req) -> None:
    """Close a card whose account the folder no longer holds, saying so (and that a pending Move now
    was not done): its moves were bound to that account."""
    from hitl.schema import STATUS_IN_PROGRESS
    note = "\n\nThe sign-in folder changed account again, so nothing more moves to this one; a new card follows."
    if req.status == STATUS_IN_PROGRESS and str(req.chosen_action or "").startswith(MOVE):
        note += " Move now was not done: the account changed again."
    _set(manager, req, req.message + note, [], dict(req.subject or {}), reopen=False)
    manager.cancel(req.id)


# ── one pass ──────────────────────────────────────────────────────────────────────────────────────

def _dispatch(workspace, repo, wid: str, mode: str, popen, to: str, ref: str) -> bool:
    import pool_manage
    try:
        return pool_manage.dispatch_retry(workspace, repo, wid, popen=popen, account_move=mode,
                                          account_to=to, account_ref=ref).get("result") == "dispatched"
    except Exception:  # noqa: BLE001 - not started: the next pass looks again
        return False


OUTCOME_FILE = "account-move-outcome.json"


def _outcome_file(wid: str) -> str:
    import core_limit_hold as clh
    return clh._seat_file(OUTCOME_FILE, wi.tmux_session_name(wid))


def record_outcome(workspace, wid: str, ref: str, mode: str, out: dict) -> None:
    """What the pool's restart for move request `ref` came to, for the pass to read. Never raises."""
    import core_limit_hold as clh
    try:
        clh.write_status(_outcome_file(wid), {"ref": ref, "mode": mode, "result": out.get("result"),
                                              "why": out.get("why") or ""}, workspace=Path(workspace))
    except (OSError, ValueError):
        pass


def outcome(workspace, wid: str, ref: str) -> dict:
    """The recorded outcome of move request `ref`, {} while it has none."""
    import core_limit_hold as clh
    try:
        data = json.loads(clh.status_read_path(_outcome_file(wid), Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("ref") == ref else {}


# The pane reasons a Move now is not carried out for, in the card's words.
NOT_NOW = {BUSY: "a turn was running", DIALOG: "its screen showed something other than the prompt",
           UNREAD: "its screen could not be read"}


def _remind(workspace, waiting: list) -> bool:
    from local_record import write_text_whole
    from proactive_routing import proactive_filename
    names = ", ".join(waiting)
    line_ = (f"Still on the old account after {int(WAIT_REMIND_S // 60)} minutes: {names}. Each waits for its "
             "work to finish; the \"Moving sessions to the new account\" card has a Move now button for each.")
    try:
        write_text_whole(Path(workspace) / "results" / proactive_filename(f"account-move-{int(time.time() * 1000)}"),
                         f"[dm-only]\n{line_}\n")
        return True
    except OSError:
        return False


def _label(to: str) -> str:
    """"email · organisation" of the account `to` names, read while the folder still holds it; else ""."""
    import core_limit_hold as clh
    from claude_account import LABEL_SEPARATOR, identity_for
    who = identity_for(str(clh.launch_config_dir() or ""), to) or {}
    return LABEL_SEPARATOR.join(p for p in (who.get("email", ""), who.get("organization", "")) if p)


def _adopted(workspace) -> str:
    """The switch whose adoption card already closed, "" when none."""
    import core_limit_hold as clh
    try:
        data = json.loads(clh.status_read_path(ADOPTED_FILE, Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("key") or "") if isinstance(data, dict) else ""


def _switch_card_id(to: str, switch: dict) -> str:
    """The id of the one card a switch may raise, so a pass finds it again once it has closed. It names the
    account and the switch record's own epoch too: a key alone comes back when the history is written anew."""
    named = f"{SOURCE}:{to}:{switch['key']}:{switch.get('epoch')}"
    return "hitl_" + hashlib.sha256(named.encode()).hexdigest()[:12]


def _settled_state(state) -> str:
    """A continue record's state as the card reads it: "sent" only once confirmed."""
    return "sent" if state in ("sent", None) else "unknown"


def _standing(workspace, stood: dict, sid: str, label: str, where: str, key: str) -> bool:
    """Keep in `stood` ({id: {"label", "on"}}) that session `sid` stood at its limit since switch `key`: seen there, or a
    continue sent for it. True once it was seen going on after that."""
    import core_limit_hold as clh
    if where in (AT_LIMIT, DRAFT):
        stood[sid] = {"label": label, "on": False}
    elif sid not in stood:
        if sid == CORE:
            try:
                rec = json.loads(clh.status_read_path(clh.ACCOUNT_CONTINUE_FILE, Path(workspace)).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                rec = {}
        else:
            rec = continued_for(workspace, sid)
        if not isinstance(rec, dict) or rec.get("key") != key:
            return False
        stood[sid] = {"label": label, "on": False}
    if where == GOING:
        stood[sid]["on"] = True
    return stood[sid]["on"]


def _adopt_pass(workspace, repo, manager, to: str, now: float, runner) -> dict:
    """The pass with no stored sign-in file: nothing restarts. For each switch of the folder's sign-in
    (core_limit_hold.observe_switch), each worker stopped at its usage limit is sent continue; the card closes once each
    session that stood at the limit, the core too, was seen going on, or after CARD_GIVE_UP_S, saying so."""
    import core_limit_hold as clh
    from hitl.cards import choice_request
    from hitl.schema import STATUS_IN_PROGRESS
    switch = clh.observe_switch(workspace, clh.launch_config_dir(), clh.running_account(workspace), now)
    if not switch:
        return {"result": "unread"}
    key, since = switch["key"], float(switch["since"])
    card, others = _card(manager, to, key)
    for old in others:  # another switch since: that card's sessions are this one's now
        _withdraw(manager, old)
    if switch["gen"] < 1:
        return {"result": "settled", "to": to}
    seen = look(workspace, to, runner)
    fresh = clh.switch_due(switch, now)
    subj = dict(card.subject) if card is not None else {"source": SOURCE, "to": to, "switch": key, "started": now}
    subj.setdefault("to_label", _label(to))
    continued = dict(subj.get("continued") or {})
    stood = {k: dict(v) for k, v in (subj.get("stood") or {}).items()}
    _standing(workspace, stood, CORE, "The core", seen["core_where"], key)
    for wid, w in seen["workers"].items():
        _standing(workspace, stood, wid, w["label"], w["where"], key)
    sent, held = [], {}  # held: why each seat still on the menu got no Escape, for the pass's log
    for wid, w in seen["workers"].items():
        # On the new account only on evidence: a launch on it since the switch.
        if w["status"] == NOT_RUNNING or (w["status"] == ON_NEW and float(w.get("launched_at") or 0) >= since):
            continued.pop(wid, None)
            continue
        if w.get("stopped") not in ("", None, LEFT) and (continued.get(wid) != "sent" or w["stopped"] == "login"):
            out = continue_parked(workspace, repo, wid, key, runner=runner, now=now, fresh=fresh)
            result = out["result"]
            if result == "sent":
                sent.append(wid)
            if result in ("sent", "unknown", "already"):
                continued[wid] = _settled_state(out.get("state") or result)
            elif result == "menu":
                w.update(status=MENU, detail=str(out.get("why") or ""))
                held[wid] = w["detail"] or "its one Escape is spent, or the switch is no longer recent"
                continue
            elif result == "refused":
                w.update(status=STOPPED, detail=str(out.get("why") or ""))
                continue
        elif wid not in continued and continued_for(workspace, wid).get("key") == key:
            continued[wid] = _settled_state(continued_for(workspace, wid).get("state"))  # its watcher sent it
        st = continued.get(wid)
        w["status"] = (WENT_ON if stood.get(wid, {}).get("on") else CONTINUED if st == "sent" else UNCONFIRMED if st
                       else UNKNOWN if w["status"] == UNKNOWN else ADOPTING)
        if w["status"] == UNCONFIRMED:
            w["detail"] = str(continued_for(workspace, wid).get("why") or "")
    core = seen["core"]
    if core == ON_NEW and float(seen.get("core_at") or 0) < since:
        core = OLD
    for wid, was in stood.items():
        w = seen["workers"].get(wid)
        if was["on"] or wid == CORE or (w and w["where"] == AT_LIMIT and w["status"] != ON_NEW):
            continue
        if w is None:
            w = seen["workers"][wid] = {"label": was["label"], "why": "", "where": GONE, "stopped": ""}
        w.update(status=STOOD, detail=w["where"])
    core_on = stood.get(CORE, {"on": True})["on"]
    state = {**subj, "mode": ADOPT, "core": core, "core_stopped": seen.get("core_stopped") or "",
             "core_below": seen.get("core_below") or "", "workers": seen["workers"],
             "core_stood": "" if core_on else seen["core_where"], "continued": continued, "stood": stood}
    message, actions = render(state)
    if card is None:
        # A closed card is not raised again for its switch; a session that stops later is still sent one.
        card_id = _switch_card_id(to, switch)
        closed = manager.get(card_id)  # by its deadline, when the projector got there first
        if settled(state) or _adopted(workspace) == key or (closed is not None and closed.terminal):
            return {"result": "settled", "to": to, "continued": sent}
        # Sessions that pick the sign-in up by themselves ask nothing of the owner: no card for them.
        if not needs_owner(state):
            return {"result": "adopting", "to": to, "continued": sent, "rows": message.split("\n\n", 1)[-1]}
        req = choice_request(message, actions, f"{SOURCE}:{key}", state, runtime="claude",
                             title="Moving sessions to the new account", turn_on_action=False,
                             expires_at=float(state["started"]) + CARD_GIVE_UP_S + CARD_DEADLINE_GRACE_S, req_id=card_id)
        card = manager.create(req)
        return {"result": "carded", "to": to, "continued": sent, "hitl_id": card.id, **({"menu": held} if held else {})}
    pressed = card.status == STATUS_IN_PROGRESS
    # Closed once every session that stood at the limit has gone on, not once nothing is left to send.
    standing = needs_owner(state) or not all(was["on"] for was in stood.values())
    done = not standing or now - float(subj.get("started") or now) >= CARD_GIVE_UP_S
    if done and standing:
        message += "\n\nI stopped tracking this; a session that still stands at its limit goes on once you send it a message."
    changed = message != card.message or [a.id for a in card.actions] != [a["id"] for a in actions]
    if pressed or changed or state != card.subject:
        _set(manager, card, message, actions, state, reopen=pressed or (changed and not done))
    if done:
        manager.resolve(card.id)
        try:
            clh.write_status(ADOPTED_FILE, {"key": key, "at": now}, workspace=Path(workspace))
        except (OSError, ValueError):
            pass
    return {"result": "closed" if done else "updated", "to": to, "continued": sent, "hitl_id": card.id,
            **({"menu": held} if held else {})}


def run_pass(workspace, repo, *, runner=subprocess.run, popen=subprocess.Popen, now=None, manager=None) -> dict:
    """Look at every session on the core's folder and bring the one card up to date. With no stored
    sign-in file nothing restarts (_adopt_pass). With one, move the workers that are at a safe moment
    and act on a pressed "Move now". Nothing is done when the folder's account cannot be read."""
    import core_limit_hold as clh
    from hitl.cards import choice_request, manager_for
    from hitl.schema import STATUS_IN_PROGRESS
    now = time.time() if now is None else now
    workspace = Path(workspace)
    if rem.suspension(workspace):
        return {"result": "suspended"}
    to = clh.account_fingerprint(clh.launch_config_dir())
    if not to:
        return {"result": "unread"}
    manager = manager or manager_for(workspace)
    if adopts(clh.launch_config_dir()):
        return _adopt_pass(workspace, repo, manager, to, now, runner)
    card, others = _card(manager, to)
    for old in others:  # the folder moved on again: that card's account is not the one to move to
        _withdraw(manager, old)
    seen = look(workspace, to, runner)
    if card is None and settled(seen):
        return {"result": "settled", "to": to}
    subj = dict(card.subject) if card is not None else {"source": SOURCE, "to": to, "started": now}
    subj.setdefault("to_label", _label(to))
    tries, asked, since, notes = (dict(subj.get(k) or {}) for k in ("tries", "asked", "since", "notes"))
    pressed = card.chosen_action if card is not None and card.status == STATUS_IN_PROGRESS else None
    moved = []
    for wid, w in seen["workers"].items():
        if w["status"] != OLD:
            for d in (asked, since, notes):
                d.pop(wid, None)
            continue
        since.setdefault(wid, now)
        req = asked.get(wid) if isinstance(asked.get(wid), dict) else None
        done_ = outcome(workspace, wid, req["ref"]) if req else {}
        if done_.get("result") == "skipped":
            # Nothing was restarted: not a spent try, and the row shows its reason again.
            asked.pop(wid, None)
            if req.get("mode") == "safe":
                tries[wid] = max(0, int(tries.get(wid) or 0) - 1)
            else:
                notes[wid] = f"Move now was not done: {done_.get('why') or 'it was skipped'}."
            req = None
        if pressed == MOVE + wid:
            if w["why"] in NOT_NOW:
                notes[wid] = f"Move now was not done: {NOT_NOW[w['why']]}."
                continue
            ref = f"{now:.3f}:now"
            if _dispatch(workspace, repo, wid, "now", popen, to, ref):
                asked[wid] = {"at": now, "ref": ref, "mode": "now"}
                notes.pop(wid, None)
                w["status"] = MOVING
                moved.append(wid)
            continue
        if req and now - float(req.get("at") or 0) < MOVE_AGAIN_S:
            w["status"] = MOVING
            continue
        if int(tries.get(wid) or 0) >= MOVE_TRIES:
            w["status"] = FAILED
            continue
        ref = f"{now:.3f}:safe"
        if not w["why"] and _dispatch(workspace, repo, wid, "safe", popen, to, ref):
            tries[wid] = int(tries.get(wid) or 0) + 1
            asked[wid] = {"at": now, "ref": ref, "mode": "safe"}
            w["status"] = MOVING
            moved.append(wid)
    state = {**subj, "mode": RESTART, "core": seen["core"], "workers": seen["workers"], "tries": tries,
             "asked": asked, "since": since, "notes": notes}
    message, actions = render(state)
    if card is None:
        req = choice_request(message, actions, f"{SOURCE}:{to}", state, runtime="claude",
                             title="Moving sessions to the new account", turn_on_action=False,
                             expires_at=float(state["started"]) + CARD_GIVE_UP_S + CARD_DEADLINE_GRACE_S)
        card = manager.create(req)
        return {"result": "carded", "to": to, "moved": moved, "hitl_id": card.id}
    done = settled(state) or now - float(subj.get("started") or now) >= CARD_GIVE_UP_S
    waiting = [w["label"] for wid, w in state["workers"].items()
               if w["status"] in (OLD, FAILED) and now - float(since.get(wid) or now) >= WAIT_REMIND_S]
    if waiting and not subj.get("reminded") and not done:
        state["reminded"] = _remind(workspace, waiting)
    if done and not settled(state):
        message += "\n\nI stopped tracking this; a session still on the old account moves at its next restart."
    if pressed is not None or message != card.message or [a.id for a in card.actions] != [a["id"] for a in actions]:
        _set(manager, card, message, actions, state, reopen=pressed is not None or not done)
    elif state != card.subject:
        _set(manager, card, card.message, actions, state, reopen=False)
    if done:
        manager.resolve(card.id)
    return {"result": "closed" if done else "updated", "to": to, "moved": moved, "hitl_id": card.id}


def follow(workspace, repo, *, for_s=FOLLOW_FOR_S, every_s=FOLLOW_EVERY_S, sleep=time.sleep, clock=time.time,
           **kw) -> dict:
    """`run_pass` every `every_s` until no card is open or `for_s` has passed."""
    start, out = clock(), {}
    while True:
        out = run_pass(workspace, repo, now=clock(), **kw)
        if out.get("result") in ("settled", "closed", "unread", "suspended") or clock() - start >= for_s:
            return out
        sleep(every_s)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--workspace", default=None)
    p.add_argument("--repo", default=str(_REPO))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pass")
    f = sub.add_parser("follow")
    f.add_argument("--for", dest="for_s", type=float, default=FOLLOW_FOR_S)
    f.add_argument("--every", type=float, default=FOLLOW_EVERY_S)
    a = p.parse_args(argv)
    from workspace_default import resolve_workspace
    ws = Path(a.workspace) if a.workspace else Path(resolve_workspace())
    try:
        out = (run_pass(ws, a.repo) if a.cmd == "pass"
               else follow(ws, a.repo, for_s=a.for_s, every_s=max(a.every, 5.0)))
    except (OSError, ValueError) as e:
        out = {"result": "failed", "why": type(e).__name__}
    print(json.dumps(out, sort_keys=True))
    return 1 if out.get("result") == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
