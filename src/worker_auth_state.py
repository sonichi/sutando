#!/usr/bin/env python3
"""Is a Claude CLI pane still signed out? One reading for every supervisor.

An expired login leaves one trace: the CLI answers the prompt with a single `⎿`
line ("Login expired · Please run /login", "Not logged in · Please run /login",
"OAuth access token has expired · Please run /login"), ends the turn in 0-1 s and
returns to its idle footer. No gate is on screen, so a monitor that reads "idle
footer, no gate" as recovery closes the owner's card while the seat is still
signed out.

Which lines ARE that refusal is not decided here. The banner grammar is
cli_wedge.py's `needs-login` live-banner family — the one grammar the seat
monitor's pane gate and the pool sweep already read a pane through — so a new
CLI wording is added there once. This module owns the reading over time: which
refusal still stands, and what clears it. Only positive evidence on the pane
clears the state:

- `login_expired(pane)` is the latest login-refusal line when nothing after it
  shows the CLI signed in again, else None. The words inside a turn that ran (a
  tool result quoting them, then the agent's own `●` line) are not a refusal.
- `authenticated_turn(pane)` is True only when no refusal stands AND the pane
  holds a completed turn that did work, or the CLI's "Login successful" line.
  A newer typed prompt, a spinner or an empty capture prove nothing.

- `refusal_answered(pane)` is True when a refusal is on the pane and something after it
  shows the CLI signed in again: the first frame that proves the refusal is over.

- `signed_in_since(text)` is the clearing rule on its own: does `text`, the pane
  below a login marker, show "Login successful", the agent's `●` output, a `⏺`
  tool call, or a completed turn that outran a refusal (one finishes in 0-1 s
  with nothing but its `⎿` line)? runtime-health.py's `needs_login` finds its
  marker line with its own, broader marker set and reads "signed in after it"
  through this function, so the Console strip and the seat monitor never
  disagree about one pane.

- `idle_since_sign_in(pane)` is True when "Login successful" is the newest thing on a
  Claude pane: no turn ran, finished or was submitted after it.

"Login successful" counts only as /login's own result row (`  ⎿  Login successful`, or at
column 0 once the frame scrolled) with no agent output before it in its turn; the words
in a tool result, the agent's prose or a quoted prompt are not a sign-in.

A watcher re-arm or a task-status row is not readable from the pane, so that
evidence belongs to the pool sweep, not to this reading.
"""
from __future__ import annotations

import os.path as _osp
import re
import sys as _sys
import unicodedata
from typing import List, Optional, Tuple

_sys.path.insert(0, _osp.dirname(_osp.abspath(__file__)))
from cli_wedge import needs_login_line  # noqa: E402 — the one banner grammar

# /login's own result row: "  ⎿  Login successful", or that row at column 0 once the
# frame has scrolled. Indented text without the glyph is prose or a quoted prompt.
LOGGED_IN_AGAIN = re.compile(r"login successful\.?", re.I)
_RESULT_ROW = re.compile(r"^(?:\s*⎿|\S)")
# The CLI's turn verb ("Cooked", "Sautéed"): a letter of any script, then letters or the
# combining marks `re` has no \p{M} for (Latin, Greek, Cyrillic and general-use blocks).
VERB_START = r"[^\W\d_]"
VERB_MARKS = "\u0300-\u036f\u0483-\u0489\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f"
VERB = rf"{VERB_START}(?:[^\W\d_]|[{VERB_MARKS}])*"


class TurnPattern:
    """A pane-row pattern that reads its input in NFC, so a decomposed accent is one letter."""

    def __init__(self, pattern: str):
        self._re = re.compile(pattern)
        self.pattern = self._re.pattern

    def match(self, text: str):
        return self._re.match(unicodedata.normalize("NFC", text))

    def search(self, text: str):
        return self._re.search(unicodedata.normalize("NFC", text))


# The completed-turn line ("✻ Worked for 0s", "✻ Cooked for 1m 3s · done 12:32 PM"); the
# spinner reuses the glyph ("✻ Perambulating… (1m 46s · …)") and must not match.
TURN_DONE = TurnPattern(
    rf"^\s*✻\s+{VERB}(?:\s+for\s+(?P<dur>\d+[hms](?:\s+\d+[hms])*))?(?:\s*·\s*done\b.*)?\s*$")
_SHORT = re.compile(r"[01]s")
_PROMPT = re.compile(r"^❯")
_COMMAND_PROMPT = re.compile(r"^[❯›»]\s*/")
_LOGIN_PROMPT = re.compile(r"^[❯›»]\s*/login(?:\s|$)")
_RAN = re.compile(r"^[●⏺]")
# Codex: a response or tool step is a `•` line at column 0; the spinner shares the glyph.
CODEX = "codex"
_CODEX_RAN = re.compile(r"^•\s+\S")
_CODEX_BUSY = re.compile(r"^•\s+Working\b|esc to interrupt", re.I)
_CODEX_PROMPT = re.compile(r"^[›»]")


def login_refusal(line: str) -> bool:
    """Is this one line the CLI's login refusal? cli_wedge's needs-login family, judged
    whole: the three common words without a /login token beside them are prose."""
    return needs_login_line(line)


def _core(line: str) -> str:
    return line.strip().lstrip("⎿").strip()


def _rows(pane: Optional[str]) -> List[Tuple[str, str]]:
    """(core, raw) per non-blank line: the raw keeps the indent a quoted line carries."""
    return [(_core(ln), ln.rstrip()) for ln in (pane or "").splitlines() if ln.strip()]


def _lines(pane: Optional[str]) -> List[str]:
    return [c for c, _r in _rows(pane)]


def _ran(row: Tuple[str, str], runtime: Optional[str]) -> bool:
    raw = row[1]
    if runtime == CODEX:
        return bool(_CODEX_RAN.match(raw)) and not _CODEX_BUSY.search(raw)
    # Agent output starts at column 0; an indented bullet is a status row ("● high · /effort").
    return bool(_RAN.match(raw))


def _is_prompt(core: str, runtime: Optional[str]) -> bool:
    return bool(_PROMPT.match(core) or (runtime == CODEX and _CODEX_PROMPT.match(core)))


def _turn_start(rows, idx: int, runtime: Optional[str] = None) -> int:
    return next((i for i in range(idx - 1, -1, -1) if _is_prompt(rows[i][0], runtime)), -1)


def _real_turn(rows, done: int) -> bool:
    """The completed turn ending at `done` did work: it outran a refusal, or the agent
    answered (`●`) or called a tool (`⏺`) in it."""
    dur = TURN_DONE.match(rows[done][0]).group("dur")
    if dur and not _SHORT.fullmatch(dur):
        return True
    return any(_ran(r, None) for r in rows[_turn_start(rows, done) + 1:done])


def _sign_in_row(rows, i: int, runtime: Optional[str] = None) -> bool:
    """Row `i` is the CLI's /login result: the whole row says so, in result-row form, and
    no agent output or tool call precedes it in its turn (that would make it quoted)."""
    core, raw = rows[i]
    if not (LOGGED_IN_AGAIN.fullmatch(core) and _RESULT_ROW.match(raw)):
        return False
    start = _turn_start(rows, i, runtime)
    # A visible prompt must be a command: under a plain message the row is a quote.
    if start >= 0 and not _COMMAND_PROMPT.match(rows[start][0]):
        return False
    return not any(_ran(r, runtime) for r in rows[start + 1:i])


def _signed_in_after(rows, idx: int, runtime: Optional[str] = None) -> bool:
    for j in range(idx + 1, len(rows)):
        if _sign_in_row(rows, j, runtime) or _ran(rows[j], runtime):
            return True
        if runtime != CODEX and TURN_DONE.match(rows[j][0]) and _real_turn(rows, j):
            return True
    return False


def signed_in_since(text: Optional[str], runtime: Optional[str] = None) -> bool:
    """Does `text`, the pane below a login marker, show the CLI signed in again?
    "Login successful", the agent's own output, or a completed turn that did work."""
    return _signed_in_after(_rows(text), -1, runtime)


def login_result_in(text: Optional[str], runtime: Optional[str] = None) -> bool:
    """A "/login" prompt stands in `text` with its own "Login successful" row under it.
    Without that prompt the row may be a quote, so it is no proof here."""
    rows = _rows(text)
    return any(_sign_in_row(rows, j, runtime) and _LOGIN_PROMPT.match(rows[max(_turn_start(rows, j, runtime), 0)][0])
               for j in range(len(rows)))


def _last_refusal(rows) -> Optional[int]:
    return max((i for i, (c, _r) in enumerate(rows) if login_refusal(c)), default=None)


def login_expired(pane: Optional[str], runtime: Optional[str] = None) -> Optional[str]:
    """The refusal line the pane still stands on, or None.

    Latest refusal wins; it is void when it sits inside a turn that ran (a tool result
    quoting the words) or when anything after it shows the CLI signed in again."""
    rows = _rows(pane)
    last = _last_refusal(rows)
    if last is None:
        return None
    if any(_ran(r, runtime) for r in rows[_turn_start(rows, last, runtime) + 1:last]):
        return None
    return None if _signed_in_after(rows, last, runtime) else rows[last][0]


def auth_expired(pane: Optional[str], runtime: Optional[str] = None) -> bool:
    return login_expired(pane, runtime) is not None


def refusal_answered(pane: Optional[str], runtime: Optional[str] = None) -> bool:
    """A login refusal is on the pane and the CLI signed in after it ("Login successful",
    the agent's own output, or a completed turn that did work), in this one frame."""
    rows = _rows(pane)
    last = _last_refusal(rows)
    return last is not None and _signed_in_after(rows, last, runtime)


def authenticated_turn(pane: Optional[str], runtime: Optional[str] = None) -> bool:
    """Positive proof the session is signed in: no refusal stands, and the pane holds
    "Login successful" or a completed turn that did work. Absence of evidence is False.
    Codex has no done line: its turn is complete when a prompt follows a `•` response."""
    rows = _rows(pane)
    if login_expired(pane, runtime) is not None:
        return False
    if any(_sign_in_row(rows, i, runtime) for i in range(len(rows))):
        return True
    if runtime == CODEX:
        return any(_ran(r, runtime) and any(_is_prompt(c, runtime) for c, _x in rows[i + 1:])
                   for i, r in enumerate(rows))
    return any(TURN_DONE.match(c) and _real_turn(rows, i) for i, (c, _r) in enumerate(rows))


def idle_since_sign_in(pane: Optional[str], runtime: Optional[str] = None) -> bool:
    """The CLI signed in ("Login successful") and nothing ran, finished or was submitted
    after it. The bottom prompt row is the live composer, judged by the caller."""
    if runtime == CODEX:
        return False
    rows = _rows(pane)
    last = max((i for i in range(len(rows)) if _sign_in_row(rows, i, runtime)), default=None)
    if last is None:
        return False
    after = rows[last + 1:]
    prompts = [i for i, (c, _r) in enumerate(after) if _is_prompt(c, runtime)]
    history = after[:prompts[-1]] if prompts else after
    return not any(_ran(r, runtime) or TURN_DONE.match(r[0]) or _is_prompt(r[0], runtime)
                   or login_refusal(r[0]) for r in history)
