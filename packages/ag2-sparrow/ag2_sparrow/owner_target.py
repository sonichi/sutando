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
# The server keeps the PDFs built from such a page and deletes them with it.
_BUILT = (".tex", ".typ")
_KINDS = {"markdown": "Doc page", "html": "HTML page"}
# What a person sees: letters, digits, punctuation, symbols, and marks on a letter. Within these kinds Unicode still has
# characters that draw nothing (its Default_Ignorable ones, and six that are blank).
_SEEN = frozenset(("Lu", "Ll", "Lt", "Lm", "Lo", "Nd", "Nl", "No", "Pc", "Pd", "Ps", "Pe", "Pi", "Pf", "Po", "Sm", "Sc", "Sk", "So"))
_NOTHING = ((0x34F, 0x34F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2065, 0x2065), (0x2800, 0x2800), (0x3164, 0x3164),
            (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0xFFFC, 0xFFFC), (0x16FE4, 0x16FE4), (0x1D159, 0x1D159),
            (0x13441, 0x13442), (0xE0000, 0xE0FFF))
MARKS_MAX = 4
# U+FE0F asks for a character's coloured look. Unicode 16.0 lists it after these (emoji-variation-sequences.txt); its digits,
# # and * are left out, since they look the same with it: there it could carry what nobody sees.
EMOJI_SIGN = "\ufe0f"
_TWO_LOOKS = frozenset(chr(c) for part in (
    "A9 AE 203C 2049 2122 2139 2194-2199 21A9-21AA 231A-231B 2328 23CF 23E9-23F3 23F8-23FA 24C2 25AA-25AB 25B6 25C0 "
    "25FB-25FE 2600-2604 260E 2611 2614-2615 2618 261D 2620 2622-2623 2626 262A 262E-262F 2638-263A 2640 2642 2648-2653 "
    "265F-2660 2663 2665-2666 2668 267B 267E-267F 2692-2697 2699 269B-269C 26A0-26A1 26A7 26AA-26AB 26B0-26B1 26BD-26BE "
    "26C4-26C5 26C8 26CE-26CF 26D1 26D3-26D4 26E9-26EA 26F0-26F5 26F7-26FA 26FD 2702 2705 2708-270D 270F 2712 2714 2716 "
    "271D 2721 2728 2733-2734 2744 2747 274C 274E 2753-2755 2757 2763-2764 2795-2797 27A1 27B0 27BF 2934-2935 2B05-2B07 "
    "2B1B-2B1C 2B50 2B55 3030 303D 3297 3299 1F004 1F170-1F171 1F17E-1F17F 1F202 1F21A 1F22F 1F237 1F30D-1F30F 1F315 1F31C "
    "1F321 1F324-1F32C 1F336 1F378 1F37D 1F393 1F396-1F397 1F399-1F39B 1F39E-1F39F 1F3A7 1F3AC-1F3AE 1F3C2 1F3C4 1F3C6 "
    "1F3CA-1F3CE 1F3D4-1F3E0 1F3ED 1F3F3 1F3F5 1F3F7 1F408 1F415 1F41F 1F426 1F43F 1F441-1F442 1F446-1F449 1F44D-1F44E "
    "1F453 1F46A 1F47D 1F4A3 1F4B0 1F4B3 1F4BB 1F4BF 1F4CB 1F4DA 1F4DF 1F4E4-1F4E6 1F4EA-1F4ED 1F4F7 1F4F9-1F4FB 1F4FD "
    "1F508 1F50D 1F512-1F513 1F549-1F54A 1F550-1F567 1F56F-1F570 1F573-1F579 1F587 1F58A-1F58D 1F590 1F5A5 1F5A8 "
    "1F5B1-1F5B2 1F5BC 1F5C2-1F5C4 1F5D1-1F5D3 1F5DC-1F5DE 1F5E1 1F5E3 1F5E8 1F5EF 1F5F3 1F5FA 1F610 1F687 1F68D 1F691 "
    "1F694 1F698 1F6AD 1F6B2 1F6B9-1F6BA 1F6BC 1F6CB 1F6CD-1F6CF 1F6E0-1F6E5 1F6E9 1F6F0 1F6F3"
).split() for low, _, high in (part.partition("-"),) for c in range(int(low, 16), int(high or low, 16) + 1))
# Letters of other alphabets, and two of the Latin one's own, that look like a Latin one, each in the case in which it does.
_LOOKS = str.maketrans(
    "АВЕЅІЈКМНОРСТУҮХԌԚԜӀ" "аеѕіјорсухһԁԛԝӏ" "ΑΒΕΖΗΙΚΜΝΟΡΤΥΧ" "αικορυϲν" "Ϲɑɡ" "ՕՏՍԼ" "օսոհց",
    "ABESIJKMHOPCTYYXGQWI" "aesijopcyxhdqwl" "ABEZHIKMNOPTYX" "aikopucv" "Cag" "OSUL" "ounhg")
# Signs that look alike within the Latin ones.
_STROKES = str.maketrans("I1|0", "lllO")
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
    """The part of `line` a person sees, every kind of space as a plain one. A mark counts on a letter of its own writing
    only, since it may draw nothing on another, and no more than MARKS_MAX of them, since more run over the lines around
    them. The emoji sign counts right after a character of its list."""
    out, marks, letter = [], MARKS_MAX, ""
    for char in line:
        kind = unicodedata.category(char)
        if char.isspace():
            out.append(" ")
            marks = MARKS_MAX
        elif char == EMOJI_SIGN and out and out[-1] in _TWO_LOOKS:
            out.append(char)
            marks = MARKS_MAX
        elif any(low <= ord(char) <= high for low, high in _NOTHING):
            continue
        elif kind in ("Mn", "Mc"):
            writing = unicodedata.name(char, "").partition(" ")[0]
            if marks < MARKS_MAX and writing and writing in ("COMBINING", letter):
                out.append(char)
            marks += 1
        elif kind in _SEEN:
            out.append(char)
            marks, letter = (0, unicodedata.name(char, "").partition(" ")[0]) if kind[0] == "L" else (MARKS_MAX, "")
    return "".join(out)


def shown(text: str, limit: int = SHOWN_MAX) -> str:
    """`text` as a card shows it: one line, nothing hidden, no quotation mark that could end ours, nothing a client
    turns into a link or a mention."""
    text = " ".join(_QUOTES.sub("'", seen(unicodedata.normalize("NFC", text or ""))).split())
    return broken_up(text if len(text) <= limit else text[:limit - 1] + "…")


def broken_up(text: str) -> str:
    """`text` without a link, an address or a mention for a client to find."""
    return re.sub(r"@(?=\S)", "@ ", re.sub(r"\](?=[(\[:])", "] ", text).replace("://", ": //"))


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


# In the server's description of `plain`, word for word (its services/actions/room/operations.py, NAMES_NOTIFY_NOBODY). An older
# server knows the option and still notifies a member whose name merely stands in the text, which no card can show.
SAYS_WHO_IS_NOTIFIED = "A name that only stands in the text notifies nobody."


def sends_as_written(call: agent_actions.Client, room: str) -> str:
    """The revision of the Action by which this server sends a message exactly as it is written (`plain`): shown so, and
    notifying nobody that the text doesn't mention. "" when it can't: it may format it, and say something else than the card."""
    try:
        got = call.tool("room.actions.describe", {"action": "room.message.send", "room_id": room})
    except agent_actions.ActionError as e:
        if e.transient:
            raise
        raise Unreadable(str(e)) from None
    known = got.get("input_schema") if isinstance(got.get("input_schema"), dict) else {}
    options = known.get("properties") if isinstance(known.get("properties"), dict) else {}
    plain = options.get("plain") if isinstance(options.get("plain"), dict) else {}
    # A server that ignores unknown options would format the text and still say that it was sent.
    can = (got.get("action") == "room.message.send" and plain.get("type") == "boolean"
            and isinstance(plain.get("description"), str) and SAYS_WHO_IS_NOTIFIED in plain["description"]
            and known.get("additionalProperties") is False)
    return got["action_revision"] if can and isinstance(got.get("action_revision"), str) else ""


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
    """Whether two texts, both as the server gave them, look the same on a card."""
    one, two = (shown(text.replace(EMOJI_SIGN, "")) for text in (a, b))
    # Before NFKC too: it turns the Greek letter that looks like a c into an s.
    alike, too = (unicodedata.normalize("NFKC", text.translate(_LOOKS)).translate(_LOOKS) for text in (one, two))
    return one.casefold() == two.casefold() or alike.casefold() == too.casefold() or alike.translate(_STROKES) == too.translate(_STROKES)


def read_page(call: agent_actions.Client, room: str, kind: str, new_name: str = "") -> Seen:
    """A listed page as the server has it now. Gone only when this agent, in the room, read the list without it: from
    outside nobody can tell."""
    if not _LISTED.fullmatch(kind):
        raise Refused("a room's main page or whiteboard can't be removed or renamed this way")
    try:
        rooms = _mine(call, room)
    except Gone as e:
        raise Unreadable(str(e)) from None
    room_name = _named(rooms[room].get("name"))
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
    if _family(mine) == "markdown" and title.strip().lower().endswith(_BUILT):
        facts["builds"] = True
    if _namesakes(rooms, room):
        facts["topic"] = _told_by_topic(call, rooms, room, _about(call, room))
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
    """The minute in UTC, so that two reads agree when this computer changed its time zone in between."""
    try:
        at = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return f"{(at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(timezone.utc):%Y-%m-%dT%H:%M}Z"


def local(minute: str) -> str:
    """A `_minute` as a card shows it: in this computer's time zone."""
    at = datetime.fromisoformat(minute.replace("Z", "+00:00")).astimezone()
    return f"{at.day} {at:%b %Y, %H:%M}"


def read_room(call: agent_actions.Client, room: str, agent: str, owner: str) -> Seen:
    """A room a message is to go to, with who can read what is written there."""
    rows = _mine(call, room)
    name = str(rows[room].get("name") or "")
    facts = {"room": _named(name)}
    meta = _about(call, room)
    rule, listed = meta.get("join_rule"), meta.get("directory_listed")
    if not rule or not isinstance(listed, bool):
        raise Unreadable("who can join the room is not known")
    facts.update(rule=rule, listed=listed, history=meta.get("history_visibility") or "shared",
                 guests=_guests(call, room, {agent, owner}))
    if _namesakes(rows, room):
        facts["topic"] = _told_by_topic(call, rows, room, meta)
    return Seen(facts, {"room": room, "name": name})


def _about(call: agent_actions.Client, room: str) -> dict:
    """The room's settings and topic."""
    try:
        return (call.tool("room.inspect", {"room_id": room}).get("room") or {}).get("safe_metadata") or {}
    except agent_actions.ActionError as e:
        if e.transient:
            raise
        raise Unreadable(str(e)) from None


def _namesakes(rows: dict, room: str) -> list:
    """The other rooms this agent is in whose names look the same on a card."""
    name = str(rows[room].get("name") or "")
    return [r for r in rows if r != room and _same(str(rows[r].get("name") or ""), name)]


def _told_by_topic(call: agent_actions.Client, rows: dict, room: str, meta: dict) -> str:
    """The topic that tells `room` from its namesakes. Unfit when none does."""
    topic = str(meta.get("topic") or "")
    for other in _namesakes(rows, room):
        if not shown(topic) or _same(str(_about(call, other).get("topic") or ""), topic):
            raise Unfit("another room has the same name")
    return shown(topic)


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
