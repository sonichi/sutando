"""A menu card the agent posts as its own ask of the owner: it has an id of its own, acts as long as it
waits, and is closed under that id once the owner presses on a menu of its kind."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Callable, Optional

import agent_card as ac
import issued_cards
from local_record import write_whole

ASK_TTL_S = 86400  # an unanswered ask ends after a day, and its buttons with it
MENUS = ("state", "asked-menus")


def ends_ms(asks: bool, now: float) -> Optional[int]:
    """When an asked menu ends (`expires_at`); None for one the owner opened."""
    return int((now + ASK_TTL_S) * 1000) if asks else None


def _short(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def own(card: dict, operation_id: str, asks: bool) -> tuple:
    """(card, how long its buttons act). An asked menu gets an id no other menu has, the same one for a
    repeat of the same send, so closing it says nothing about the next menu of its kind."""
    if not asks:
        return card, issued_cards.TTL_S
    return dict(card, id=f"{card['id']}.{_short(operation_id)}"), ASK_TTL_S


def menu_id(card_id: object) -> str:
    """The id of the kind of menu `card_id` is: an asked menu's without its own part."""
    return str(card_id or "").split(".", 1)[0]


def _at(ws: Path, card_id: str, room: str) -> Path:
    return Path(ws).joinpath(*MENUS) / f"{card_id}.{_short(room)}.json"


def posted(ws: Path, card: dict, room: str, out: dict, asks: bool) -> None:
    """Record an asked menu that went out. A menu the owner opened leaves a waiting one waiting."""
    if not asks or out.get("status") != "posted" or not out.get("event_id"):
        return
    path = _at(ws, card["id"], room)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_whole(path, {"id": card["id"], "event": out["event_id"], "expires_at": card["expires_at"]})
    except OSError as e:
        out["why"] = f"the menu will not be closed ({type(e).__name__})"


def _waiting(ws: Path, card_id: str, room: str) -> list:
    """[(path, record)] of the asked menus of the kind `card_id` in `room` not yet closed, oldest first."""
    found = []
    for path in Path(ws).joinpath(*MENUS).glob(f"{card_id}.*.{_short(room)}.json"):
        try:
            asked = json.loads(path.read_text(encoding="utf-8"))
            found.append((path, {"id": str(asked["id"]), "event": str(asked["event"]),
                                 "expires_at": int(asked["expires_at"])}))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda one: one[1]["expires_at"])


def pressed(ws: Path, card_id: str, title: str, room: str, headers: dict,
            post: Callable[[str, dict, str], dict], now: float, also: tuple = ()) -> None:
    """After a press that answers the ask, on any menu of the kind `card_id` (or on a card in `also`), post
    the id of each asked menu of that kind still waiting once more as done. A press on an asked menu answers
    that one and older ones, never one asked since. One whose time is over is only forgotten. `post(body,
    card, operation_id)` is the caller's sender; a failed send keeps the record."""
    clicked = (ac.card_click(headers) or {}).get("card_id")
    if menu_id(clicked) != card_id and clicked not in also:
        return
    waiting = _waiting(ws, card_id, room)
    if clicked != card_id and clicked not in also:
        ids = [asked["id"] for _, asked in waiting]
        waiting = waiting[:ids.index(clicked) + 1] if clicked in ids else []
    words = f"{title}: answered."
    for path, asked in waiting:
        if asked["expires_at"] > now * 1000:
            body, card = ac.build(asked["id"], "done", title=title, avatar_=ac.avatar(initial=title[0]),
                                  status="Answered", text=words, body=words)
            if post(body, card, f"asked-menu:{asked['id']}:{asked['event']}:done").get("status") != "posted":
                continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass  # a repeat send has the same operation id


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
