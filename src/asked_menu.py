"""A menu card the agent posts as its own ask of the owner: it has an id of its own, acts as long as it
waits, and is closed under that id once the owner presses on a menu of its kind."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import time
from pathlib import Path
from typing import Callable, NamedTuple, Optional

import agent_card as ac
import issued_cards
from local_record import write_whole

ASK_TTL_S = 86400  # an unanswered ask ends after a day, and its buttons with it
MENUS = ("state", "asked-menus")
ENDED = "this ask has already ended; ask again as a new one"


class Ask(NamedTuple):
    """When an asked menu was first meant, later than every earlier send, and the end its card shows."""
    asked_at: float
    ends_at: float


def ends_ms(asks: bool, now: float) -> Optional[int]:
    """When an asked menu ends (`expires_at`); None for one the owner opened."""
    return int((now + ASK_TTL_S) * 1000) if asks else None


def over(ends_at: Optional[float]) -> bool:
    """Whether the end a card shows has passed; a card without one has not ended."""
    return ends_at is not None and ends_at <= time.time()


def _short(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def own(ws: Path, card: dict, operation_id: str, asks: bool, now: float) -> tuple:
    """(card, its Ask; None for a menu the owner opened). An asked menu gets an id no other menu has, and its
    end counts from when this send was first meant: a repeat of the same send has the same id and end."""
    if not asks:
        return card, None
    try:
        first = issued_cards.intend(ws, operation_id, now=now)
    except OSError:
        first = now  # the send needs the same ledger, so it fails and says so
    ends = ends_ms(True, first)
    return dict(card, id=f"{card['id']}.{_short(operation_id)}", expires_at=ends), Ask(first, ends / 1000)


def menu_id(card_id: object) -> str:
    """The id of the kind of menu `card_id` is: an asked menu's without its own part."""
    return str(card_id or "").split(".", 1)[0]


def _at(ws: Path, card_id: str, room: str) -> Path:
    return Path(ws).joinpath(*MENUS) / f"{card_id}.{_short(room)}.json"


def posted(ws: Path, card: dict, room: str, out: dict, ask: Optional[Ask]) -> None:
    """Record an asked menu that went out. A menu the owner opened leaves a waiting one waiting."""
    if ask is None or out.get("status") != "posted" or not out.get("event_id"):
        return
    path = _at(ws, card["id"], room)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_whole(path, {"id": card["id"], "event": out["event_id"], "asked_at": ask.asked_at,
                           "ends_at": ask.ends_at})
    except OSError as e:
        out["why"] = f"the menu will not be closed ({type(e).__name__})"


def _waiting(ws: Path, card_id: str, room: str) -> list:
    """[(path, record)] of the asked menus of the kind `card_id` in `room` not yet closed, oldest first."""
    found = []
    for path in Path(ws).joinpath(*MENUS).glob(f"{card_id}.*.{_short(room)}.json"):
        try:
            asked = json.loads(path.read_text(encoding="utf-8"))
            found.append((path, {"id": str(asked["id"]), "event": str(asked["event"]),
                                 "asked_at": float(asked["asked_at"]), "ends_at": float(asked["ends_at"])}))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda one: one[1]["asked_at"])


def answering(ws: Path, card_id: str, event: str) -> Optional[tuple]:
    """(event, when it was first meant) of the live menu of the kind `card_id` posted as
    `event`, for `pressed`; None for any other card. Read before the press acts: that may replace the menu."""
    entry = issued_cards.live(ws, event)
    if entry is None or menu_id(entry.get("card_id")) != card_id:
        return None
    return event, float(entry.get("issued_at") or 0)


def pressed(ws: Path, card_id: str, title: str, room: str, menu: Optional[tuple],
            post: Callable[[str, dict, str], dict], now: float) -> None:
    """After a press that answers the ask, on `menu` (from `answering`), post the id of each asked menu of
    that kind still waiting once more as done, and end its buttons unless it is the one pressed. Only that
    one and older ones are answered, never one asked since. One whose time is over is only forgotten.
    `post(body, card, operation_id)` is the caller's sender; a failed send keeps the record."""
    if menu is None:
        return
    words = f"{title}: answered."
    for path, asked in _waiting(ws, card_id, room):
        if asked["asked_at"] > menu[1]:
            continue
        if asked["ends_at"] > now:
            body, card = ac.build(asked["id"], "done", title=title, avatar_=ac.avatar(initial=title[0]),
                                  status="Answered", text=words, body=words)
            if post(body, card, f"asked-menu:{asked['id']}:{asked['event']}:done").get("status") != "posted":
                continue
        try:
            if asked["event"] != menu[0]:
                issued_cards.settle(ws, asked["event"])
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
