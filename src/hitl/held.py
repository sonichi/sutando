"""An approving tap that came with words: the card stays open, and says where things stand.

A card's driver presses its button and never reads what was typed with it, so a Yes with a condition
would run before anyone saw the condition. Such a tap presses nothing (`hitl.replies`); the words go
to an agent, whose finding is put on the card (`scripts/card-finding.py`), and only a Yes without
words goes ahead. Everything here is in the card's stored record, so a restart changes nothing.
"""

from __future__ import annotations

import re
from typing import Any, Dict

KEY = "held"                 # on a requirement's subject: {taps: {event id: words}, label, at, finding, late}
TAPS_KEPT = 8
FINDING_MAX = 600
UNREAD_AFTER_S = 600.0       # no finding for this long: the card says nobody has answered


# A runtime event names a terminal option by its words only; an option that is not plainly a no is held.
_REFUSES = re.compile(r"\s*(?:no|deny|reject|decline|cancel|don['’]?t|do not)\b", re.I)


def approves(req: Any, action: Any) -> bool:
    """True for a button that lets the waiting session go on with what it asked about."""
    if action.kind == "tui_select":
        return req.kind != "choice" and not _REFUSES.match(action.label)
    return action.kind.startswith("allow") or action.kind == "continue"


def state(req: Any) -> Dict[str, Any]:
    found = (req.subject or {}).get(KEY)
    return found if isinstance(found, dict) else {}


def take(req: Any, event_id: str, words: str, label: str, now: float) -> None:
    """Record a held-back tap; its words are new, so an earlier finding no longer answers them."""
    taps = {**(state(req).get("taps") or {}), event_id: words}
    req.subject = {**(req.subject or {}), KEY: {"taps": dict(list(taps.items())[-TAPS_KEPT:]), "label": label, "at": now}}


def unread(req: Any, now: float) -> bool:
    """A card still waiting on its words for too long, and not yet saying so."""
    held = state(req)
    return bool(held) and req.status == "pending" and not held.get("finding") and not held.get("late") \
        and now - float(held.get("at") or 0) >= UNREAD_AFTER_S


def line(req: Any) -> str:
    """What the card says below its message, else ""."""
    held = state(req)
    if not held or req.chosen_action:
        return ""
    label = held.get("label") or "Yes"
    if req.terminal:
        return (f"Closed without a second “{label}”. The one you typed words with was never pressed, "
                "so Sutando did not run this for you.")
    if req.status != "pending":
        return ""
    again = f"press “{label}” without typing anything"
    if held.get("finding"):
        return f"Not run yet. What I found: {held['finding']}\n\nTo run it, {again}."
    if held.get("late"):
        return f"Not run yet: nobody has answered your words so far. Ask in chat, or to run it, {again}."
    return "Not run yet. Your words are being checked first, and the answer will appear here."
