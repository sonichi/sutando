"""An approving tap that came with words: the card stays open, and says where things stand.

A card's driver presses its button and never reads what was typed with it, so a Yes with a condition
would run before anyone saw the condition. Such a tap presses nothing (`hitl.replies`); the words go
to an agent, whose finding is put on the card (`scripts/card-finding.py`), and only then a Yes without
words goes ahead. Everything here is in the card's stored record, so a restart changes nothing.
"""

from __future__ import annotations

import re
import secrets
from typing import Any, Dict

KEY = "held"   # on a requirement's subject: {taps: {event id: {words, check, code}}, check, code, answered, label, at, ...}
TAPS_KEPT = 8
FINDING_MAX = 600
UNREAD_AFTER_S = 600.0       # no finding for this long: the card says nobody has checked
UNCHECKED = "Run it without the check"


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


def refusing_label(req: Any) -> str:
    return next((a.label for a in req.actions if a.kind.startswith("reject")
                 or (a.kind == "tui_select" and _REFUSES.match(a.label))), "")


def _open_now(req: Any) -> str:
    """What the owner can press while the words are being checked, or when that is again."""
    no = refusing_label(req)
    return f"“{no}” is open." if no else (f"“{state(req).get('label') or 'Yes'}” opens when the check ends, "
                                          f"{UNREAD_AFTER_S / 60:.0f} minutes at the latest.")


def still_checking(req: Any) -> str:
    """The answer to a Yes pressed while its words are being checked."""
    return f"Still checking your words. {_open_now(req)}"


def _own_labels(req: Any) -> None:
    labels = state(req).get("labels") or {}
    for action in req.actions:
        action.label = labels.get(action.id, action.label)


def typed_names(req: Any, action: Any) -> tuple:
    """What a typed reply may call a button: its label or id, but only the label once nobody checked."""
    return (action.label,) if action.id in (state(req).get("labels") or {}) else (action.label, action.id)


def note(req: Any, finding: str = "", late: bool = False) -> None:
    """Put the finding on the card, or that nobody checked: then no button is a plain Yes any more."""
    _own_labels(req)
    held = {k: v for k, v in state(req).items() if k not in ("finding", "late", "labels")}
    if finding:
        held.update(finding=finding, answered=held.get("check"))
    elif late:
        yes = [a for a in req.actions if approves(req, a)]
        held.update(late=True, labels={a.id: a.label for a in yes})
        for action in yes:
            action.label = UNCHECKED if len(yes) == 1 else f"{UNCHECKED}: {action.label}"
    req.subject = {**req.subject, KEY: held}


def take(req: Any, event_id: str, words: str, action_id: str, now: float) -> None:
    """Record a held-back tap; its words are new, so an earlier finding no longer answers them."""
    _own_labels(req)
    label = next(a.label for a in req.actions if a.id == action_id)
    was = state(req)
    check, code = int(was.get("check") or 0) + 1, secrets.token_hex(4)
    answered = was.get("answered") or 0
    taps = {**(was.get("taps") or {}), event_id: {"words": words, "check": check, "code": code}}
    spent = [e for e, t in taps.items() if t["check"] <= answered][:-TAPS_KEPT]
    req.subject = {**(req.subject or {}), KEY: {"taps": {e: t for e, t in taps.items() if e not in spent}, "check": check, "code": code,
                                                "answered": answered, "label": label, "at": now}}


def asked(req: Any, event_id: str) -> tuple:
    """(the code of the check this tap's words began, earlier words on the card still without an answer)."""
    held = state(req)
    taps = held.get("taps") or {}
    tap = taps.get(event_id) or {"check": 0, "code": ""}
    check = tap["check"]
    return tap["code"], [t["words"] for t in taps.values() if (held.get("answered") or 0) < t["check"] < check]


def unread(req: Any, now: float) -> bool:
    """A card still waiting on its words for too long, and not yet saying so."""
    held = state(req)
    return checking(req) and now - float(held.get("at") or 0) >= UNREAD_AFTER_S


def checking(req: Any) -> bool:
    """The typed words have no answer yet, and the card has not said that none came: a Yes waits."""
    held = state(req)
    return bool(held) and req.status == "pending" and not held.get("finding") and not held.get("late")


def line(req: Any) -> str:
    """What the card says below its message, else ""."""
    held = state(req)
    if held.get("after") and req.chosen_action:
        chosen = next((a.label for a in req.actions if a.id == req.chosen_action), req.chosen_action)
        return f"Your words came too late: “{chosen}” had already been taken."
    if held and any(a.id == req.chosen_action and a.kind == "open_terminal" for a in req.actions):
        dropped = "" if held.get("finding") else ", so the check of your words was dropped on this card"
        return f"You opened the terminal{dropped}. No “{held.get('label') or 'Yes'}” was sent from here."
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
        return "Nobody checked your words. Nothing was run."
    return ("Not run yet. Your words are being checked first, and the answer will appear here. "
            f"{_open_now(req)}")
