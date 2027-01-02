"""A menu card the agent posts as its own ask of the owner: remembered, and closed under its own id
once the owner presses on it."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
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
    """Record an asked menu that went out. A menu the owner opened leaves a waiting one waiting."""
    if not asks or out.get("status") != "posted" or not out.get("event_id"):
        return
    path = _at(ws, card["id"], room)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_whole(path, {"event": out["event_id"]})
    except OSError as e:
        out["why"] = f"the menu will not be closed ({type(e).__name__})"


def pressed(ws: Path, card_id: str, title: str, room: str, headers: dict,
            post: Callable[[str, dict, str], dict], also: tuple = ()) -> Optional[dict]:
    """After a press that answers the ask, on any menu of this id (or on a card in `also`), post the
    waiting menu's id once more as done. `post(body, card, operation_id)` is the caller's sender, which
    must not ledger the card: that would retire a menu opened since. A failed send keeps the record."""
    if (ac.card_click(headers) or {}).get("card_id") not in (card_id, *also):
        return None
    path = _at(ws, card_id, room)
    try:
        event = str(json.loads(path.read_text(encoding="utf-8"))["event"])
    except (OSError, ValueError, KeyError, TypeError):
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


def if_answered(run: Callable, close: Callable[[], object]):
    """`run()`, a card handler's action that prints its answer; `close()` after one that answers the ask.
    Refused, failed, a further question ("asked") or an answer marked `waits` leave it waiting."""
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said):
            got = run()
    finally:
        print(said.getvalue(), end="")
    try:
        answer = json.loads(said.getvalue().strip().splitlines()[-1])
        status, waits = answer.get("status"), answer.get("waits")
    except (IndexError, ValueError, AttributeError):
        return got
    if not waits and status not in ("refused", "failed", "asked", ac.FORGED):
        try:
            close()    # the press already acted: a menu left unclosed ends at its expires_at
        except Exception as e:  # noqa: BLE001
            print(f"asked menu not closed: {type(e).__name__}", file=sys.stderr)
    return got
