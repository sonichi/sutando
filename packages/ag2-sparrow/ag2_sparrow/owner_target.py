"""What a card about removing or renaming a page, or sending a message, may say: read by the listener itself.

`read` looks the thing up at S.space. `facts` is every value the card's lines are made from, and `bound` what else must
still be so when the owner's yes is used (ids, the whole title, the content hash). Comparing two reads therefore covers
all that a card showed. Nothing an agent wrote gets in here but the ids it named."""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from typing import NamedTuple

from . import agent_actions
from .agent_identity import valid_mxid

SHOWN_MAX = 80
# The server takes 1 to 50 for a page of the room list.
READ_LEAST, ROOMS_A_PAGE, ROOM_PAGES_MAX, DIRECT_MAX = 1024, 50, 40, 40
PAGES_LIST, PAGES_READ = "room.commons.pages.list", "room.commons.pages.read"
MEMBERS, ACCESS = "room.members.list", "room.member_access.read"
_ROOM_ID = r"![A-Za-z0-9._=/+-]{1,200}(?::[A-Za-z0-9.:-]{1,200})?"
_PAGE = re.compile(rf"page (?P<page>\S{{1,80}}) in (?P<room>{_ROOM_ID})")
_LISTED = re.compile(r"(markdown|html)-[a-z0-9]{8}")
_KINDS = {"markdown": "Doc page", "html": "HTML page"}
# What a person sees: letters, digits, punctuation, symbols, and marks on a letter. Within these kinds Unicode still has
# characters that draw nothing (its Default_Ignorable ones, and four that are blank).
_SEEN = frozenset(("Lu", "Ll", "Lt", "Lm", "Lo", "Nd", "Nl", "No", "Pc", "Pd", "Ps", "Pe", "Pi", "Pf", "Po", "Sm", "Sc", "Sk", "So"))
_NOTHING = ((0x34F, 0x34F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2065, 0x2065), (0x2800, 0x2800), (0x3164, 0x3164),
            (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0xFFFC, 0xFFFC), (0x16FE4, 0x16FE4), (0x1D159, 0x1D159),
            (0xE0000, 0xE0FFF))
MARKS_MAX = 4
_QUOTES = re.compile("[\"“”„‟«»＂]")


class Gone(Exception):
    """A list that was read shows that the thing is not there."""


class Out(Gone):
    """This agent is not in the room itself."""


class Unreadable(Exception):
    """The server refused the read, or its answer lacks what the card must say: whether the thing is there is not known."""


class Unfit(Exception):
    """It was read, and no card can name it: nobody could tell it from another one."""


class NoChat(Unfit):
    """No direct chat of only the two was found."""


class Refused(Exception):
    """Such a thing can't be removed or renamed. The message is one clause for the asker."""


class Seen(NamedTuple):
    facts: dict
    bound: dict


def seen(line: str) -> str:
    """The part of `line` a person sees, every kind of space as a plain one. A mark counts on a letter only, and no more
    than MARKS_MAX of them: more run over the lines around them."""
    out, marks = [], MARKS_MAX
    for char in line:
        kind = unicodedata.category(char)
        if char.isspace():
            out.append(" ")
            marks = MARKS_MAX
        elif any(low <= ord(char) <= high for low, high in _NOTHING):
            continue
        elif kind in ("Mn", "Mc"):
            if marks < MARKS_MAX:
                out.append(char)
            marks += 1
        elif kind in _SEEN:
            out.append(char)
            marks = 0
    return "".join(out)


def shown(text: str, limit: int = SHOWN_MAX) -> str:
    """`text` as a card shows it: one line, nothing hidden, no quotation mark that could end ours, nothing a client
    turns into a link or a mention."""
    text = " ".join(_QUOTES.sub("'", seen(unicodedata.normalize("NFC", text or ""))).split())
    return broken_up(text if len(text) <= limit else text[:limit - 1] + "…")


def broken_up(text: str) -> str:
    """`text` without a link, an address or a mention for a client to find."""
    return re.sub(r"@(?=\S)", "@ ", text.replace("](", "] (").replace("://", ": //"))


def account(mxid: str, mine: str) -> str:
    """The account name to show for `mxid`, with its server when that is not this agent's."""
    if not valid_mxid(mxid):
        return "unknown"
    name, _, server = mxid[1:].partition(":")
    return shown(name if server == mine.partition(":")[2] else f"{name} on {server}")


def page(text: str) -> "tuple[str, str] | None":
    """(room, page) named as `page <kind> in <room id>`; None when it is not that."""
    m = _PAGE.fullmatch(" ".join(text.split()))
    return (m["room"], m["page"]) if m else None


def place(text: str) -> "tuple[str, str] | None":
    """("room", id) or ("person", account) as the agent names where a message goes."""
    what, _, name = " ".join(text.split()).partition(" ")
    if (what == "room" and re.fullmatch(_ROOM_ID, name)) or (what == "person" and valid_mxid(name)):
        return what, name
    return None


def _read(call: agent_actions.Client, action: str, room: str, arguments: "dict | None" = None) -> dict:
    try:
        return call.read(action, arguments or {}, room)
    except agent_actions.ActionError as e:
        if e.transient:
            raise
        raise Unreadable(str(e)) from None


def _rooms(call: agent_actions.Client) -> dict:
    """{id: row} of every room this agent is in. Unreadable unless the list was read to its end."""
    rows, cursor = {}, ""
    for _ in range(ROOM_PAGES_MAX):
        try:
            got = call.tool("room.list", {"limit": ROOMS_A_PAGE, **({"cursor": cursor} if cursor else {})})
        except agent_actions.ActionError as e:
            if e.transient:
                raise
            raise Unreadable(str(e)) from None
        if not isinstance(got.get("rooms"), list):
            break
        rows.update({r["room_id"]: r for r in got["rooms"] if isinstance(r, dict) and isinstance(r.get("room_id"), str)})
        cursor = got.get("next_cursor") or ""
        if not cursor:
            return rows
    raise Unreadable("the list of rooms was not read to its end")


def _mine(call: agent_actions.Client, room: str) -> dict:
    rows = _rooms(call)
    if room not in rows:
        raise Out("this agent is not in the room")
    return rows


def _named(text) -> str:
    """The name for the card. Unfit when it holds what nobody sees: the owner would not know which thing it is."""
    text = str(text or "")
    if len(seen(text)) != len(text):
        raise Unfit("its name holds hidden characters")
    name = shown(text)
    if not name:
        raise Unfit("it has no name")
    return name


def _same(a: str, b: str) -> bool:
    return shown(a).casefold() == shown(b).casefold()


def read_page(call: agent_actions.Client, room: str, kind: str, new_name: str = "") -> Seen:
    """A listed page as the server has it now. Gone only when this agent, in the room, read the list without it: from
    outside nobody can tell."""
    if not _LISTED.fullmatch(kind):
        raise Refused("a room's main page or whiteboard can't be removed or renamed this way")
    try:
        room_name = _named(_mine(call, room)[room].get("name"))
    except Gone as e:
        raise Unreadable(str(e)) from None
    rows = _read(call, PAGES_LIST, room).get("pages")
    if not isinstance(rows, list):
        raise Unreadable("the page list says nothing")
    rows = [r for r in rows if isinstance(r, dict)]
    mine = next((r for r in rows if r.get("kind") == kind), None)
    if mine is None:
        raise Gone("the page is not in the room's list")
    title = str(mine.get("title") or "")
    facts = {"title": _named(title), "room": room_name, **_which(mine, [r for r in rows if _same(str(r.get("title") or ""), title)])}
    taken = [r for r in rows if r is not mine and new_name and _same(str(r.get("title") or ""), new_name)]
    if taken:
        facts["taken"] = shown(str(taken[0].get("title")))
    content = _read(call, PAGES_READ, room, {"kind": kind, "max_bytes": READ_LEAST}).get("content_hash")
    if not content:
        raise Unreadable("the page's content has no hash")
    return Seen(facts, {"room": room, "page": kind, "title": title, "content": content})


def _family(row: dict) -> str:
    return str(row.get("kind") or "").partition("-")[0]


def _which(mine: dict, alike: list) -> dict:
    """What tells `mine` from the pages that would look the same on a card; {} when there is none."""
    if len(alike) < 2:
        return {}
    kind = {"kind": _KINDS[_family(mine)]}
    alike = [r for r in alike if _family(r) == _family(mine)]
    if len(alike) < 2:
        return kind
    edits = [_minute(r.get("edited_at")) for r in alike]
    if all(edits) and edits.count(_minute(mine.get("edited_at"))) == 1:
        return {**kind, "edited": _minute(mine["edited_at"])}
    return {**kind, "place": [r is mine for r in alike].index(True) + 1, "alike": len(alike)}


def _minute(when) -> str:
    try:
        at = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
    except ValueError:
        return ""
    at = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone()
    return f"{at.day} {at:%b %Y, %H:%M}"


def read_room(call: agent_actions.Client, room: str, agent: str, owner: str) -> Seen:
    """A room a message is to go to, with who can read what is written there."""
    rows = _mine(call, room)
    name = str(rows[room].get("name") or "")
    facts = {"room": _named(name)}
    try:
        meta = (call.tool("room.inspect", {"room_id": room}).get("room") or {}).get("safe_metadata") or {}
    except agent_actions.ActionError as e:
        if e.transient:
            raise
        raise Unreadable(str(e)) from None
    rule, listed = meta.get("join_rule"), meta.get("directory_listed")
    if not rule or not isinstance(listed, bool):
        raise Unreadable("who can join the room is not known")
    facts.update(rule=rule, listed=listed, history=meta.get("history_visibility") or "shared",
                 guests=_guests(call, room, {agent, owner}))
    if sum(_same(str(r.get("name") or ""), name) for r in rows.values()) > 1:
        facts["topic"] = _told_by_topic(call, rows, room, name, meta)
    return Seen(facts, {"room": room, "name": name})


def _told_by_topic(call: agent_actions.Client, rows: dict, room: str, name: str, meta: dict) -> str:
    topic = shown(str(meta.get("topic") or ""))
    for other in rows:
        if other != room and _same(str(rows[other].get("name") or ""), name):
            try:
                view = call.tool("room.inspect", {"room_id": other}).get("room") or {}
            except agent_actions.ActionError as e:
                if e.transient:
                    raise
                raise Unreadable(str(e)) from None
            if not topic or _same(str((view.get("safe_metadata") or {}).get("topic") or ""), topic):
                raise Unfit("another room has the same name")
    return topic


def _members(call: agent_actions.Client, room: str) -> dict:
    rows = _read(call, MEMBERS, room).get("members")
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) and valid_mxid(r.get("user_id") or "") for r in rows):
        raise Unreadable("the member list is not clear")
    return {r["user_id"]: str(r.get("display_name") or "") for r in rows}


def _guests(call: agent_actions.Client, room: str, known: set) -> str:
    """"yes", "no" or "unknown": whether somebody in the room has guest access or none by the room's own settings. A
    room that leaves that to each agent, or does not say, is "unknown"."""
    others = [m for m in _members(call, room) if m not in known]
    if not others:
        return "no"
    try:
        access = _read(call, ACCESS, room)
    except Unreadable:
        return "unknown"
    if access.get("authoritative") is not True:
        return "unknown"
    rest = str(access.get("others") or "").lower()
    rest = "team" if rest.startswith("team") else "guest" if rest.startswith(("guest", "no access")) else ""
    named = access.get("tiers") if isinstance(access.get("tiers"), dict) else {}
    tiers = [named.get(m, rest) for m in others]
    return "yes" if any(t in ("guest", "none") for t in tiers) else "no" if all(t == "team" for t in tiers) else "unknown"


def read_person(call: agent_actions.Client, person: str, agent: str, room: str = "") -> Seen:
    """The direct chat with `person`, only the two in it. `room`: the one an earlier read found."""
    if room:
        _mine(call, room)
        members = _members(call, room)
        if person not in members:
            raise Gone("the person left the direct chat")
    else:
        direct = [r for r, row in _rooms(call).items() if row.get("kind") == "dm"][:DIRECT_MAX]
        found = [(r, m) for r in direct if set(m := _members(call, r)) == {agent, person}]
        if not found:
            raise NoChat(f"none of only the two among {len(direct)} direct chats")
        room, members = found[0]
    if set(members) != {agent, person}:
        raise Unfit("somebody else is in the direct chat")
    return Seen({"person": _named(members[person]), "account": account(person, agent)}, {"room": room, "members": sorted(members)})


def read(call: agent_actions.Client, act: dict, agent: str, owner: str, bound: "dict | None" = None) -> Seen:
    """What `act` (as the agent's block named it) is about, now. `bound`: what the card before was bound to."""
    if act["do"] in ("remove", "rename"):
        return read_page(call, act["room"], act["page"], act.get("new_name", ""))
    if act["to"] == "person":
        return read_person(call, act["name"], agent, (bound or {}).get("room", ""))
    return read_room(call, act["name"], agent, owner)
