#!/usr/bin/env python3
"""Reads Claude Code's open `/model` menu whole, and closes it; nothing is ever chosen in it.

`read` moves the mark with Down only (it comes round at the end), once round, looks after every key, puts the rows together by their numbers, and closes the menu with Escape. The keys it presses
are Down and Escape: neither chooses, and Down in an empty input box does nothing, so a key that lands late is harmless
(Up would call back an earlier message there). It goes round where the whole list is in view too: what the menu says
about a row may show only while that row is marked, and in a low window the list scrolls. A list counts only when it is whole, 1 to the last row, every line of
every look recognized (runtime_models.menu_frame), no number seen with two texts, and the window unchanged.

    python3 src/limit_auto_switch.py read-menu ...   # the same reading by hand
"""
from __future__ import annotations

import re
import time
from typing import Callable, Dict, Optional

import runtime_models

LOOK_S, STEP_S, CLOSE_S, CLOSES = 0.15, 2.0, 3.0, 3
#: How long a reading may keep the menu open, for whoever must not take it for a question (self_opened_gate).
OPEN_S = 45.0
_ANSWER = re.compile(r"^\s*❯ /model\s*\n+\s*⎿\s+(.+)$", re.M)


def answer(pane: Optional[str]) -> str:
    """Claude Code's own line under the last `/model` on screen: "Kept model as ..." when nothing was chosen."""
    said = _ANSWER.findall(pane or "")
    return said[-1].strip() if said else ""


def read(look: Callable[[], Optional[str]], press: Callable[[str], object], sleep=time.sleep, clock=time.monotonic) -> Dict:
    """{"rows": {number: text} or None, "why": what made it unclear, "closed": bool, "kept": bool}. `kept` is True when
    Claude Code says that it kept the model."""
    rows, why = _walk(look, press, sleep, clock)
    closed = _close(look, press, sleep, clock)
    said, end = "", clock() + CLOSE_S
    while closed and clock() < end and not said:
        sleep(LOOK_S)
        said = answer(look())
    kept = said.startswith("Kept model as")
    if rows is not None and not (closed and kept):
        rows, why = None, said if closed and said else "the menu did not close" if not closed else "no word that the model was kept"
    return {"rows": rows, "why": why, "closed": closed, "kept": kept, "said": said}


def _frame(look, sleep, clock, moved=None) -> Optional[Dict]:
    """The menu as it stands once drawn: with `moved`, once the mark is no longer there. A look at a half-drawn menu is
    looked at again; what is still not recognized after STEP_S is returned as it is."""
    end, frame = clock() + STEP_S, None
    while True:
        frame = runtime_models.menu_frame(look()) or frame
        if frame and not frame["unknown"] and frame["at"] != moved:
            return frame
        if clock() >= end:
            return frame
        sleep(LOOK_S)


def _walk(look, press, sleep, clock):
    frame, rows, more, first = _frame(look, sleep, clock), {}, False, None
    if frame is None:
        return None, "no menu"
    total, size, start = frame["total"], frame["size"], clock()
    for _ in range(total + 1):
        if frame["unknown"]:
            return None, frame["unknown"]
        if (frame["total"], frame["size"]) != (total, size):
            return None, "the menu changed while it was read"
        for number, text in frame["rows"].items():
            if rows.setdefault(number, text) != text:
                return None, " ".join(text.split())
        more = more or frame["more"]
        if first is not None and frame["at"] == first:
            whole = sorted(rows) == list(range(1, len(rows) + 1))
            return (rows, "") if whole and len(rows) + more == total else (None, "a row is missing")
        first = frame["at"] if first is None else first
        if clock() - start > OPEN_S / 2 or _gone(look, sleep):
            break
        at = frame["at"]
        press("Down")
        frame = _frame(look, sleep, clock, moved=at)
        if frame is None:
            return None, "the menu closed"
        after = 1 if at == runtime_models.MORE else at + 1
        if frame["at"] not in (after, 1, runtime_models.MORE) or frame["at"] == at:
            return None, "the mark did not move as expected"
    return None, "the list could not be read to its end"


def _gone(look, sleep) -> bool:
    """Whether the menu is closed: two looks in a row without it, since a half-drawn one may lack its last line."""
    if runtime_models.menu_open(look()):
        return False
    sleep(LOOK_S)
    return not runtime_models.menu_open(look())


def _close(look, press, sleep, clock) -> bool:
    """Escape only while the menu is seen open, and again only after CLOSE_S: two quick ones mean something else."""
    for _ in range(CLOSES):
        if _gone(look, sleep):
            return True
        press("Escape")
        end = clock() + CLOSE_S
        while clock() < end:
            sleep(LOOK_S)
            if _gone(look, sleep):
                return True
    return False
