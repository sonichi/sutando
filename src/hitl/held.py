"""An approving tap that came with words: the card stays open, and says where things stand.

A card's driver presses its button and never reads what was typed with it, so a Yes with a condition
would run before anyone saw the condition. Such a tap presses nothing (`hitl.replies`); the words go
to an agent, whose finding is put on the card (`scripts/card-finding.py`), and only then a Yes without
words goes ahead. Everything here is in the card's stored record, so a restart changes nothing.
"""

from __future__ import annotations

import re
import secrets
from typing import Any, Dict, Optional

KEY = "held"   # on a requirement's subject: {taps: {event id: {words, check, code}}, check, code, answered, label, at, ...}
TAPS_KEPT = 8
CLIENT_LINE_MAX = 200        # UTF-16 units: the clients drop a longer effect line and cut a longer outcome
CLIENT_FIRST_LINE_MAX = 120  # a longer first line is cut at its first sentence end, "find ." too: `headline`
FOUND = "What I found: "
FINDING_MAX = CLIENT_LINE_MAX - len(FOUND)      # the whole finding shows with the buttons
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
                                                "answered": answered, "label": label, "action": action_id, "at": now}}


def asked(req: Any, event_id: str) -> tuple:
    """(the code of the check this tap's words began, earlier words on the card still without an answer)."""
    held = state(req)
    taps = held.get("taps") or {}
    tap = taps.get(event_id) or {"check": 0, "code": ""}
    check = tap["check"]
    return tap["code"], [t["words"] for t in taps.values() if (held.get("answered") or 0) < t["check"] < check]


def read(req: Any, event_id: str) -> bool:
    """An agent has read this tap's words: only the message that carries them has the code its finding needed."""
    held = state(req)
    tap = (held.get("taps") or {}).get(event_id)
    return bool(tap) and tap["check"] <= (held.get("answered") or 0)


def unread(req: Any, now: float) -> bool:
    """A card still waiting on its words for too long, and not yet saying so."""
    held = state(req)
    return checking(req) and now - float(held.get("at") or 0) >= UNREAD_AFTER_S


def checking(req: Any) -> bool:
    """The typed words have no answer yet, and the card has not said that none came: a Yes waits."""
    held = state(req)
    return bool(held) and req.status == "pending" and not held.get("finding") and not held.get("late")


def unseen(req: Any, shown: Dict[str, Any], sent: Optional[float]) -> bool:
    """A typed reply names no revision, so its Yes counts only if what the held card says now was in the
    room (`shown`, the projection record) before the reply was sent. Without a send time, if it is there."""
    if not state(req) or req.status != "pending":
        return False
    at = shown.get("shown_at")
    return shown.get("revision", 0) < req.revision or (
        sent is not None and isinstance(at, (int, float)) and sent < at)


def look_again(req: Any, action: Any) -> str:
    """The answer to a typed Yes that was sent before the card showed what it says now."""
    return f"The card changed after you wrote. Read what it says now, then press or type “{action.label}” again."


def units(text: str) -> int:
    """A text's length as the clients count it, where an emoji is two."""
    return len(text.encode("utf-16-le")) // 2


def fit(text: str) -> str:
    """`text` as one line no longer than the clients show."""
    text = " ".join(text.split())
    if units(text) <= CLIENT_LINE_MAX:
        return text
    return text.encode("utf-16-le")[:2 * (CLIENT_LINE_MAX - 1)].decode("utf-16-le", "ignore").rstrip() + "…"


def line(req: Any) -> str:
    """What the card says below its message, else ""."""
    held = state(req)
    if held.get("after") and req.chosen_action:
        chosen = next((a.label for a in req.actions if a.id == req.chosen_action), req.chosen_action)
        return f"Your words came too late: “{chosen}” had already been taken."
    if held and _terminal_opened(req):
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
    if held.get("finding"):
        return f"{FOUND}{held['finding']}\n\nTo run it, press “{label}” without typing anything."
    if held.get("late"):
        return "Nobody checked your words. Nothing was run."
    return f"Your words are being checked first, and the answer will appear here. {_open_now(req)}"


def _terminal_opened(req: Any) -> bool:
    return any(a.id == req.chosen_action and a.kind == "open_terminal" for a in req.actions)


def _standing(req: Any) -> str:
    """Where the words stand, in the few words that go before the card's question, else ""."""
    held = state(req)
    if held.get("after") and req.chosen_action:
        return "Your words came too late"
    if not held or req.status != "pending":
        return ""
    return "Not run yet, " + ("words checked" if held.get("finding") else
                              "nobody checked your words" if held.get("late") else "checking your words")


# A first line that only names a seat or labels what follows: the web client shows the next one instead.
_LEAD_ONLY = re.compile(r"\(tmux session [^)\s]+\)\s*$|^(?:[^\W_]| ){1,24}[:：]$")


_SENTENCE_END = re.compile(r"[。？！](?=.)|[.?!](?=\s)")


def _asked_at(lines: list) -> int:
    """Which line of a message the clients show; they fold all the others behind "Details"."""
    filled = [i for i, said in enumerate(lines) if said.strip()] or [0]
    return filled[1] if len(filled) > 1 and _LEAD_ONLY.search(lines[filled[0]].strip()) else filled[0]


def headline(message: str) -> str:
    """All the owner sees of a card's message before opening "Details", on web and phone."""
    lines = re.sub(r"\r\n?", "\n", message).split("\n")
    line = lines[_asked_at(lines)].strip()
    end = _SENTENCE_END.search(line) if units(line) > CLIENT_FIRST_LINE_MAX else None
    return line[:end.start() + 1] if end else line


def _headed(req: Any) -> tuple:
    """(the message with where the words stand before its question, whether that fitted). The clients fold all
    but the question's line, and cut a long one, so a line that would become too long stays as it was."""
    standing, lines = _standing(req), req.message.split("\n")
    if not standing:
        return req.message, True
    at = _asked_at(lines)
    block = lines[at].lstrip().startswith("```")     # a command comes first: its code block stays whole
    asked = (req.message.strip().split("\n")[-1] if block else lines[at]).strip()
    line = f"{standing}: {asked}" if asked.endswith("?") or not block else f"{standing}."
    if units(line) > CLIENT_FIRST_LINE_MAX:
        if not block:
            return req.message, False
        line = f"{standing}."
    lines[at] = f"{line}\n\n{lines[at]}" if block else line
    return "\n".join(lines), True


def shown(req: Any) -> str:
    """The card's message with where the words stand."""
    text, said = _headed(req)[0], line(req)
    return f"{text}\n\n{said}" if said else text


def effects(req: Any) -> Dict[str, str]:
    """{action id: line} the clients show above the buttons of a card that waits on words, else {}."""
    if not state(req) or req.status != "pending":
        return {}
    action = state(req).get("action") or next((a.id for a in req.actions if approves(req, a)), "")
    said = line(req).split("\n")[0]
    return {action: fit(said if _headed(req)[1] else f"Not run yet. {said.removeprefix(FOUND)}")}


def closed(req: Any) -> Optional[str]:
    """How a card closed without the Yes that came with words, for its result line, else None."""
    if not state(req) or not req.terminal or (req.chosen_action and not _terminal_opened(req)):
        return None
    return fit(line(req))
