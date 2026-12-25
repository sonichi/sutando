"""The thing an agent's question to its owner is about, bound to the id the listener itself read.

The agent names it in its block (`target: page <kind> in <room id>` or `target: room <room id>`). `bind` reads its title
from the server before a card goes out, `shows` says whether the card's words name that very title, and `again` reads it
once more when the owner has said yes. What is kept is what the listener read, never the agent's notes.

This proves name and identity. It does not prove that the action is the one the card describes."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import NamedTuple

from . import agent_actions

_ROOM = r"(?P<room>![A-Za-z0-9._=/+-]{1,200}(?::[A-Za-z0-9.:-]{1,200})?)"
_PAGE = re.compile(rf"page (?P<page>readme|(?:markdown|html|board)(?:-[a-z0-9]{{1,64}})?) in {_ROOM}", re.IGNORECASE)
_WHOLE_ROOM = re.compile(rf"room {_ROOM}", re.IGNORECASE)
PAGES_LIST, PAGES_READ = "room.commons.pages.list", "room.commons.pages.read"
READ_LEAST = 1024
SAME, EDITED, GONE, RENAMED = "same", "edited", "gone", "renamed"


class Unreadable(Exception):
    """The listener can't look the target up: another kind of thing, or the server refused the read."""


class NotThere(Exception):
    """The server knows no such thing."""


class Target(NamedTuple):
    """`page`: "" for the room itself. `edited_at`, `content`: "" when the server names no time, or the page has no text.
    `place` of `alike`: which of the pages with this very title it is, in the order the room lists them. `longer`: the
    room's other titles that hold this one."""
    room: str
    page: str
    title: str
    room_name: str = ""
    edited_at: str = ""
    content: str = ""
    place: int = 0
    alike: int = 1
    longer: "tuple[str, ...]" = ()


def parse(text: str) -> "tuple[str, str] | None":
    """(room, page) the agent named, page "" for the room itself; None when it names no thing read here."""
    text = " ".join((text or "").split())
    if m := _PAGE.fullmatch(text):
        return m["room"], m["page"].lower()
    m = _WHOLE_ROOM.fullmatch(text)
    return (m["room"], "") if m else None


def flat(text: str) -> str:
    return " ".join("".join(c for c in text if c.isprintable() or c.isspace()).casefold().split())


def _room_name(call: agent_actions.Client, room: str) -> str:
    got = call.tool("room.inspect", {"room_id": room})
    got = got.get("result") if isinstance(got.get("result"), dict) else got
    view = got.get("room") if isinstance(got.get("room"), dict) else {}
    return str(view.get("name") or "")


def read(call: agent_actions.Client, room: str, page: str) -> "Target | None":
    """The thing as the server has it now, None when it is not there. Unreadable when the server refuses to say; an
    ActionError when it gave no answer."""
    try:
        name = _room_name(call, room)
        if not page:
            return Target(room, "", name, name)
        rows = [r for r in call.read(PAGES_LIST, {}, room).get("pages") or [] if isinstance(r, dict)]
        found = next((r for r in rows if r.get("kind") == page), None)
        if found is None:
            return None
        title = str(found.get("title") or "")
        alike = [r.get("kind") for r in rows if flat(str(r.get("title") or "")) == flat(title)]
        content = "" if found.get("surface") == "whiteboard" else \
            str(call.read(PAGES_READ, {"kind": page, "max_bytes": READ_LEAST}, room).get("content_hash") or "")
        return Target(room, page, title, name, str(found.get("edited_at") or ""), content, alike.index(page) + 1, len(alike),
                      tuple(t for r in rows if (t := str(r.get("title") or "")) and flat(title) in flat(t) != flat(title)))
    except agent_actions.ActionError as e:
        if e.transient:
            raise
        raise Unreadable(str(e)) from None


def bind(call: agent_actions.Client, text: str) -> Target:
    """The target an agent named, read now. Unreadable when the listener has no way to read it, NotThere when it is none."""
    named = parse(text)
    if named is None:
        raise Unreadable("no page or room is named" if not (text or "").strip() else "this kind of thing can't be looked up")
    got = read(call, *named)
    if got is None:
        raise NotThere("the target is not there")
    if not flat(got.title):
        raise Unreadable("it has no name")
    return got


def _names(words: str, title: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(flat(title))}(?!\w)", flat(words)) is not None


def shows(words: str, target: Target) -> bool:
    """Whether `words` name this target, and not another one whose title holds this one's."""
    return _names(words, target.title) and not any(_names(words, other) for other in target.longer)


def again(call: agent_actions.Client, kept: dict) -> "tuple[str, Target | None]":
    """What became of a bound target since the card: SAME, EDITED, RENAMED or GONE, and what was read now."""
    before = Target(**{**kept, "longer": tuple(kept.get("longer") or ())})
    now = read(call, before.room, before.page)
    if now is None:
        return GONE, None
    if flat(now.title) != flat(before.title):
        return RENAMED, now
    return (SAME if (now.content, now.edited_at) == (before.content, before.edited_at) else EDITED), now


def edited(target: Target) -> "datetime | None":
    try:
        at = datetime.fromisoformat(target.edited_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)
