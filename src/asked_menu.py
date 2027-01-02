"""A menu card the agent posts as its own ask of the owner: remembered, and closed under its own id
once the owner presses on it."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable, Optional

import agent_card as ac
from local_record import write_whole

ASK_TTL_S = 86400  # an unanswered ask ends after a day; its buttons outlive that
MENUS = ("state", "asked-menus")


def ends_ms(asks: bool, now: float) -> Optional[int]:
    """When an asked menu ends (`expires_at`); None for one the owner opened."""
    return int((now + ASK_TTL_S) * 1000) if asks else None


def _at(ws: Path, card_id: str, room: str) -> Path:
    return Path(ws).joinpath(*MENUS) / f"{card_id}.{hashlib.sha256(room.encode()).hexdigest()[:12]}.json"


def posted(ws: Path, card: dict, room: str, out: dict, asks: bool) -> None:
    """Record a menu that went out: an asked one waits for a press; any other takes its place unasked."""
    if out.get("status") != "posted" or not out.get("event_id"):
        return
    path = _at(ws, card["id"], room)
    try:
        if asks:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_whole(path, {"event": out["event_id"]})
        else:
            path.unlink(missing_ok=True)
    except OSError as e:
        out["why"] = f"the menu will not be closed ({type(e).__name__})"


def pressed(ws: Path, card_id: str, title: str, room: str, event: str,
            post: Callable[[str, dict, str], dict]) -> Optional[dict]:
    """Post the asked menu's id once more as done, if `event` is that menu. `post(body, card, operation_id)`
    is the caller's sender; a failed send keeps the record for the next press."""
    path = _at(ws, card_id, room)
    try:
        if not event or json.loads(path.read_text(encoding="utf-8")).get("event") != event:
            return None
    except (OSError, ValueError, AttributeError):
        return None
    words = f"{title}: answered."
    body, card = ac.build(card_id, "done", title=title, avatar_=ac.avatar(initial=title[0]), status="Answered",
                          text=words, body=words)
    out = post(body, card, f"asked-menu:{card_id}:{event}:done")
    if out.get("status") == "posted":
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass  # a repeat send has the same operation id
    return out
