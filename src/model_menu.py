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
from typing import Callable, Dict, List, Optional, Tuple

import observer_band
import runtime_models

LOOK_S, SETTLE_S, STEP_S, CLOSE_S, CLOSES = 0.15, 0.3, 3.0, 3.0, 3
#: How long a reading may keep the menu open, for whoever must not take it for a question (self_opened_gate).
OPEN_S = 45.0
# \s: a no-break space stands there. A notice above the input box is indented too, and may come and go.
_ANSWER = re.compile(r"❯\s/model\s*\n\s*⎿\s+(\S.*(?:\n[^\S\n]{4,}\S.*)*)(?:\n(?:[^\S\n].*)?)*")
_RULE = re.compile(r"^\s*[─━]{10,}")
#: The box's top rule where the session's title leaves little or nothing of it.
_TITLED = re.compile(r"^─* \S.* ─\s*$")
_TYPED = re.compile(r"^❯\s\S.*", re.M)
_TURN = re.compile(r"^[›❯]\s", re.M)


def transcript(pane: str) -> List[str]:
    """The lines of `pane` above Claude Code's input box."""
    lines = pane.splitlines()
    rules = [i for i, ln in enumerate(lines) if _RULE.match(ln) or _TITLED.match(ln) and lines[i + 1:i + 2] and lines[i + 1].startswith("❯")]
    return lines[:rules[-2] if len(rules) > 1 else len(lines)]


def _newer_turn(text: str, before: str) -> int:
    """Where a turn that began after the last `/model` in `text` starts, its end when there is none. One whose first
    typed line was in view `before` is no newer than that screen, and a command is no turn: it may change what is free."""
    at = text.rfind("❯ /model")
    turn = _TURN.search(text, at + 1) if at >= 0 else None
    typed = _TYPED.search(text, turn.start()) if turn else None
    return turn.start() if typed and typed.group()[2:3] != "/" and typed.group().rstrip() not in before else len(text)


def _answers(pane: str, before: Optional[str] = None) -> Tuple[List[str], str]:
    """What Claude Code said to each `/model` that ends the transcript, with nothing but a notice and the input box after it,
    and the transcript above those. With `before`, a queued turn that began since may stand under the last one."""
    text = observer_band.above_band("\n".join(transcript(pane)))
    if before is not None:
        text = text[:_newer_turn(text, before)].rstrip("\n")
    said = []
    while "❯ /model" in text:
        at = text.rindex("❯ /model")
        hit = _ANSWER.fullmatch(text[at:])
        if not hit:
            break
        said.insert(0, " ".join(hit.group(1).split()))
        text = text[:at].rstrip()
    return said, text


def _spoken(above: str) -> str:
    """The last line of the conversation in view: a bare `/model` is none, nor is an indented line, which may be the end
    of an answer whose `/model` is out of view."""
    lines = re.findall(r"^\S.*", above, re.M)
    return lines[-1].rstrip() if lines and not re.fullmatch(r"❯\s/model\s*", lines[-1]) else ""


def answer(pane: Optional[str], before: Optional[str]) -> str:
    """Claude Code's own line under this `/model`: "Kept model as ..." when nothing was chosen. It counts only below the
    line of the conversation that was the last one in view `before`, still in view now, and only when it was not below
    that line then. '' in any other case: an old answer confirms nothing, wherever it comes back into view."""
    (said, above), (old, was) = _answers(pane or "", before or ""), _answers(before or "")
    return said[-1] if _spoken(was) and _spoken(above) == _spoken(was) and len(said) > len(old) else ""


def read(look: Callable[[], Optional[str]], press: Callable[[str], object], before: Optional[str], sleep=time.sleep,
         clock=time.monotonic, pick: Optional[Callable[[Dict[int, str]], Optional[int]]] = None) -> Dict:
    """{"rows": {number: text} or None, "why": what made it unclear, "closed": True, False, or None when that is not sure,
    "kept": bool}. `before` is the screen before `/model` was typed; `kept` and `closed` need a new answer under it.
    With `pick`, the row it chooses is marked and looked at once more before the menu closes."""
    rows, why = _walk(look, press, sleep, clock)
    chosen = pick(rows) if rows and pick else None
    if chosen is not None:
        why = _again(look, press, sleep, clock, rows, chosen)
        rows = None if why else rows
    closed, said = _close(look, press, before, sleep, clock)
    kept = said.startswith("Kept model as")
    if rows is not None and not kept:
        rows, why = None, said or ("no word that the model was kept, so it is not sure that the menu closed" if closed is None
                                   else "the menu did not close")
    return {"rows": rows, "why": why, "closed": closed, "kept": kept, "said": said}


def _frame(look, sleep, clock, moved=None) -> Optional[Dict]:
    """The menu as it stands once drawn: with `moved`, once the mark is no longer there. It counts when two looks SETTLE_S
    apart are the same, since a note about the marked row may be drawn after the mark; one that never settles is unknown."""
    end, frame, first = clock() + STEP_S, None, None
    while True:
        seen = runtime_models.menu_frame(look())
        if seen:
            frame = seen
            if seen["unknown"] or seen["at"] == moved:
                first = None
            elif seen == first:
                return seen
            else:
                first = seen
        if clock() >= end:
            return {**frame, "unknown": "the menu kept changing"} if first else frame
        sleep(SETTLE_S if first else LOOK_S)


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


def _again(look, press, sleep, clock, rows: Dict[int, str], chosen: int) -> str:
    """'' once row `chosen` is marked and all in view still reads as in `rows`; else what does not."""
    frame = _frame(look, sleep, clock)
    for _ in range(len(rows) + 2):
        if frame is None or frame["unknown"]:
            return frame["unknown"] if frame else "the menu closed"
        other = next((text for number, text in frame["rows"].items() if rows.get(number) != text), None)
        if other is not None:
            return " ".join(other.split())
        if frame["at"] == chosen:
            return ""
        at = frame["at"]
        press("Down")
        frame = _frame(look, sleep, clock, moved=at)
    return "the chosen row was not seen again"


def _gone(look, sleep) -> bool:
    """Whether the menu is closed: two looks in a row without it, since a half-drawn one may lack its last line."""
    if runtime_models.menu_open(look()):
        return False
    sleep(LOOK_S)
    return not runtime_models.menu_open(look())


def _close(look, press, before, sleep, clock):
    """(closed, what Claude Code said). Escape only while the menu is seen open, and again only after CLOSE_S: two quick
    ones mean something else. It is closed for sure once a new answer stands there; a screen without the menu proves less."""
    for _ in range(CLOSES):
        if not _gone(look, sleep):
            press("Escape")
        end = clock() + CLOSE_S
        while clock() < end:
            sleep(LOOK_S)
            pane = look()
            said = "" if runtime_models.menu_open(pane) else answer(pane, before)
            if said:
                return True, said
    return (None if _gone(look, sleep) else False), ""
