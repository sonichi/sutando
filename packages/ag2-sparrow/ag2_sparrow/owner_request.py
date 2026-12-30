"""An agent's request that its owner approve one of three acts the listener does itself: remove a page, rename a page,
send a message.

The agent ends its answer with one `[ask-owner]` block of fields (result_markers.split_owner_ask). The listener takes it
out, reads the thing (owner_target) and writes the card; of the agent's words only `why`, `text` and `new_name` are on
it, each marked as what it is. Everything else gets no card and starts no turn. `owner_act` then does what was approved.

Switched off unless the install's config has OWNER_REQUEST_CARDS=1; then a block is only taken out and answered."""
from __future__ import annotations

import itertools
import re
import time
from datetime import datetime
from typing import NamedTuple

from . import agent_actions, agent_triggers, owner_question, owner_target, task_hold, task_io, watched_tasks
from .owner_target import broken_up, seen, shown
from .result_markers import split_owner_ask

SWITCH = "OWNER_REQUEST_CARDS"
# Who may cause a card: OWNER_AND_COLLABORATORS unless the owner of the agent widened it.
OWNER_AND_COLLABORATORS, EVERYBODY = "owner_and_collaborators", "everybody"
# WORDING: the listener's own words on a card. It goes up with any change of them, and a yes to a card of another wording
# still counts. ACTS: what the listener does on a yes. It goes up with any change of that, and the owner is asked again.
WORDING, ACTS = 1, 1
YES_DAYS = owner_question.EXPIRES_S // (24 * 3600)
WHY_MAX, MESSAGE_MAX, NAME_MAX, PROMPT_MAX = 600, 200, 80, 2000
PER_DAY, OPEN_EACH, OPEN_ALL, CARDS_MAX = 3, 1, 5, 2
ASKED = "I've asked my owner."
LATER = "I can't put this to my owner right now. I'll ask as soon as I can."
UNCONFIRMED = "I tried to ask my owner, but I can't confirm yet that the question arrived."
NO_CARD = "I can't get this kind of request approved by card yet. Please ask my owner directly."
OTHER = "I'm already asking my owner about something else you asked for here. Please send me this one as a new message."
TEXT_LAST = "I couldn't put this to my owner: the block must end with `text:`, and the other fields go before it."
NOT_ASKED = "This needs my owner's OK, and I couldn't ask them. Please ask them directly."
NOT_FOUND = "I couldn't look up what this is about"
NO_CHAT = "I couldn't find a chat with them"
NOT_SHOWN = "I can't show them clearly enough what this is about"
FORMATS = "this server might show the message in the room differently from the card"
LIMITS = {"day": "I can't put another question from you to my owner today.",
          "sender": "I'm still waiting for my owner's answer to your last request, so I haven't asked about this one.",
          "all": "I can't put this to my owner right now. Please ask again later."}
AGAIN = "You said yes before, but it has changed since. This is how it is now:"
AGAIN_UNSURE = "You said yes before. I can't confirm whether it was done, and it has changed since. This is how it is now:"
AGAIN_ACT = "You said yes before, but what I do on a yes has changed since. This is how it is now:"

_NAMES = "do|target|new_name|to|text|why"
_FIELD = re.compile(rf"[ \t]*({_NAMES}):(.*)", re.DOTALL)
_SLIP = re.compile(rf"[ \t]*(?:{_NAMES}):")
_SHAPES = {"remove": {"do", "target"}, "rename": {"do", "target", "new_name"}, "send": {"do", "to", "text"}}
_BREAKS = re.compile("\r\n|[\n\r\v\f\x85  ]")
# Who a message notifies: the whole room, a full id, and a short name as the server's own pattern finds one, here also
# before a colon (a mail address is none). `plain` changes nothing of that, and an agent that is named gets the message as a task.
_NOTIFIES = re.compile(r"@room\b|@[^\s:@]+:[^\s:]+|(?<![\w./#=+\-@])@([a-z0-9._=/+\-]+)(?![\w\-/+=@]|\.[\w\-])", re.IGNORECASE)
# Links a client shows as other words than their address: Markdown's, matrix.to, and the link pages of the spaces, each
# named `to.` before its server, whichever server that is. A host written with %, with other letters than ASCII or with xn-- for them could be any.
_OTHER_WORDS = re.compile(r"\][(:]|://[^\s/?#]*(?:%|[^\x00-\x7f]|(?<![\w-])xn--)|matrix\.to|(?<![\w.-])to\.(?:[\w-]+\.)*space(?![\w-]|\.\w)", re.IGNORECASE)
# States in which this install still waits for the owner, or acts: an equal request joins them.
_RUNNING = ("sending", "unknown", "open", "approved", "doing", "held")


class Request(NamedTuple):
    """`body`: what of the answer goes to the asker. `asked`: whether a card stands or is on its way. `line`: what the
    asker hears about it, "" when no block was in the answer. `why`: for the log, never a room."""
    body: str
    asked: bool = False
    line: str = ""
    why: str = ""


class NoCard(Exception):
    """The block is none of the three acts."""


class TextNotLast(NoCard):
    """A line after `text:` starts with a field name: the field was written in the wrong place."""


def switched_on(host: owner_question.Host) -> bool:
    return str(host.cfg.get(SWITCH) or "").strip() == "1"


def may_ask(headers: dict, askers: str = OWNER_AND_COLLABORATORS) -> str:
    """"" when a turn on this task may ask the owner, else why not. Never for one that was not addressed to this agent."""
    if agent_triggers.unaddressed_room_message(headers):
        return "the message was not addressed to this agent"
    kind = task_io.turn_policy(headers, allow_non_owner=True).kind
    if kind in (task_io.OWNER, task_io.COLLABORATOR) or askers == EVERYBODY:
        return ""
    return "only the owner and collaborators may cause a question to the owner"


def fields(words: str) -> dict:
    """The block's fields; `why` may have several lines, and all that follows `text:` is text, whatever it looks like.
    NoCard when a field is repeated or a line is in none."""
    got: dict = {}
    name = ""
    for line in words.replace("\r\n", "\n").split("\n"):
        if name == "text" and _SLIP.match(line):
            raise TextNotLast("a field stands after text")
        if name != "text" and (m := _FIELD.fullmatch(line)):
            name = m[1]
            if name in got:
                raise NoCard(f"{name} stands twice")
            got[name] = [m[2]]
        elif name in ("text", "why") or (name and not line.strip()):
            got[name].append(line)
        else:
            raise NoCard("a line belongs to no field")
    return {k: "\n".join(v).strip(" \t\n") for k, v in got.items()}


def wanted(words: str) -> dict:
    """What the block asks for. NoCard when it is none of the three acts, NotAsked when that act can't be put on a card."""
    got = fields(words)
    do = got.get("do", "")
    if set(got) - {"why"} != _SHAPES.get(do) or not all(got[k] for k in _SHAPES[do]):
        raise NoCard("not one of the three acts with exactly its fields")
    act, why = {"do": do}, got.get("why", "")
    if len(why) > WHY_MAX:
        raise owner_question.NotAsked("my reason is too long to show whole")
    if do == "send":
        to = owner_target.place(got["to"])
        if to is None:
            raise owner_question.NotAsked(NOT_FOUND, "`to` names no room or person")
        _plain(got["text"])
        return {**act, "to": to[0], "name": to[1], "text": got["text"], "why": why}
    target = owner_target.page(got["target"])
    if target is None:
        raise owner_question.NotAsked(NOT_FOUND, "`target` names no page")
    act.update(room=target[0], page=target[1])
    if do == "rename":
        name = got["new_name"]
        if len(name) > NAME_MAX or shown(name) != name:
            raise owner_question.NotAsked(f"the new name has to be plain and at most {NAME_MAX} characters")
        act["new_name"] = name
    return {**act, "why": why}


def _plain(text: str) -> None:
    if any(seen(line) != line or line != line.rstrip() for line in text.split("\n")):
        raise owner_question.NotAsked("the text holds hidden characters or spaces at the end of a line, which I can't show them. Joined emojis have such "
                                      "characters, and so do some words in Persian and several Indian languages")
    if _OTHER_WORDS.search(text):
        raise owner_question.NotAsked("the text holds a link that they would see as other words than its address")
    if _NOTIFIES.search(text):
        raise owner_question.NotAsked("the text names somebody with an @, which would notify them, and the card can't show that")


def who_asks(headers: dict, agent: str) -> str:
    """The card's first line, from the attested headers: what the asker is, then the name they gave themselves."""
    kind = task_io.turn_policy(headers, allow_non_owner=True).kind
    if kind == task_io.OWNER:
        return "You asked:"
    what = "A collaborator" if kind == task_io.COLLABORATOR else "A team member" if headers.get("access_tier") == "team" else "A guest"
    name, account = shown(headers.get("sender_name") or ""), owner_target.account(headers.get("user_id") or "", agent)
    return f"{what} who goes by “{name}” (account {account}) asks:" if name else f"{what} with the account {account} asks:"


def _nth(n: int) -> str:
    return f"{n}{'th' if n % 100 in (11, 12, 13) else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _reach(facts: dict) -> str:
    """Who can read what is written in the room."""
    room, rule, listed = f"“{facts['room']}”", facts["rule"], facts["listed"]
    first = (f"{room} is open to anybody" + (", and anybody can find it in the list." if listed else " who has the link.") if rule == "public"
             else f"{room} is open to everybody in a space it belongs to." if rule in ("restricted", "knock_restricted")
             else f"{room} is private." + (" It is in the public list." if listed else ""))
    older = {"world_readable": "Anybody can read it without joining.", "shared": "People who join later can read older messages."}.get(
        facts["history"], "People who join later can't read older messages.")
    guests = {"yes": "Guests are in it.", "no": "No guests are in it."}.get(facts["guests"], "I can't tell whether guests are in it.")
    return f"{first} {older} {guests}"


def sentence(act: dict, facts: dict, edited: str = "") -> list:
    """The listener's own lines, from the act and the facts alone. `edited`: the time of the last edit in the words of a
    card that went out."""
    about = f" Another room has the same name. This one's topic is “{facts['topic']}”." if facts.get("topic") else ""
    if act["do"] == "send":
        if "person" in facts:
            return [f"Send this message to “{facts['person']}” (account {facts['account']}).", f"Only “{facts['person']}” and I are in that chat."]
        return [f"Send this message to the room “{facts['room']}”.{about}", _reach(facts)]
    thing = f"the {facts.get('kind', 'page')} “{facts['title']}” in “{facts['room']}”" + (
        f", last edited {edited or owner_target.local(facts['edited'])}" if "edited" in facts
        else f", the {_nth(facts['place'])} of {facts['alike']} with this name" if "place" in facts else "")
    if act["do"] == "remove":
        built = " PDFs built from it are deleted." if facts.get("builds") else ""
        return [f"Remove {thing}.{about}", f"I can't undo this. Its text stays stored in the room, and pages under it move to the top level.{built}"]
    comma = "," if "edited" in facts or "place" in facts else ""
    return [f"Rename {thing}{comma} to “{act['new_name']}”.{about}",
            *([f"“{facts['room']}” already has a page called “{facts['taken']}”."] if "taken" in facts else [])]


def button(act: dict, facts: dict) -> str:
    if act["do"] == "send":
        return f"Send it to “{facts.get('person') or facts['room']}”"
    return f"Remove “{facts['title']}”" if act["do"] == "remove" else f"Rename it to “{act['new_name']}”"


def _until(now: float) -> str:
    at = datetime.fromtimestamp(now + owner_question.EXPIRES_S).astimezone()
    return f"Open until {at.day} {at:%B %Y}, {at.hour % 12 or 12}:{at:%M %p} ({at:%Z}). After a yes I have {YES_DAYS} days to do it."


def _quoted(text) -> list:
    """Each line as a quote. An empty one keeps its space: without it a client shows the bare sign."""
    return [f"> {line.rstrip()}" for line in text]


def message_on(card: str) -> str:
    """The text to send, read back from the card's own lines. It has to read the cards of an earlier WORDING too."""
    lines = card.partition("\nThe message:\n")[2].split("\n")
    return "\n".join(line[2:] for line in itertools.takewhile(lambda line: line.startswith(">"), lines))


def words(record: dict, facts: dict, now: float) -> dict:
    """The card as it goes out now: `prompt` and `options`, and what `as_shown` makes them from again. NotAsked when it doesn't fit whole."""
    said = {"until": _until(now), "edited": owner_target.local(facts["edited"]) if "edited" in facts else ""}
    return {**_card(record, facts, **said), **said, "wording": WORDING, "acts": ACTS}


def as_shown(record: dict) -> bool:
    """Whether the card the owner answered says what `record` holds now. Its words are made anew, so a yes never counts
    for something else than what the card showed."""
    if record.get("wording") != WORDING:        # an update came between: the text of a message still has to be the card's
        return record["act"]["do"] != "send" or message_on(record["prompt"]) == record["act"]["text"]
    try:
        card = _card(record, record["facts"], record.get("until") or "", record.get("edited") or "")
    except (KeyError, owner_question.NotAsked):
        return False
    return card == {k: record.get(k) for k in card}


def _card(record: dict, facts: dict, until: str, edited: str) -> dict:
    act = record["act"]
    lines = [record["asker"], *([record["again"]] if record.get("again") else []), *sentence(act, facts, edited), until]
    if act["do"] == "send":
        lines += ["", "The message:", *_quoted(act["text"].split("\n"))]
    if record.get("message"):
        lines += ["", f"Their message: “{record['message']}”"]
    if act["why"]:
        lines += ["", "In the agent's own words:", *_quoted(
            broken_up(seen(line)) for line in _BREAKS.split(act["why"]))]
    prompt = "\n".join(lines)
    if act["do"] == "send" and message_on(prompt) != act["text"]:
        raise owner_question.NotAsked("I can't show them the text exactly as it would be sent")
    if len(prompt) > PROMPT_MAX:
        raise owner_question.NotAsked("the message is too long to show whole" if act["do"] == "send" else "it is too long to show whole")
    return {"prompt": prompt, "options": [{"id": "approve", "label": button(act, facts)}, {"id": "decline", "label": "No"}]}


def equal_open(host: owner_question.Host, tid: str, record: dict, seen: owner_target.Seen) -> bool:
    """Whether this install already puts the same act, on the same thing in the same state, to the owner for the same
    asker. The server can't tell: the two cards differ in the day they are open until."""
    same = {"act": {**record["act"], "why": ""}, "by": record["by"], "facts": seen.facts, "bound": seen.bound}
    return any(t != tid and r["state"] in _RUNNING and r.get("act") and not host.settled(t)
               and {"act": {**r["act"], "why": ""}, "by": r.get("by"), "facts": r.get("facts"), "bound": r.get("bound")} == same
               for t, r in task_hold.asks(host.result_dir).items())


def renewed(call: agent_actions.Client, host: owner_question.Host, tid: str, record: dict) -> dict:
    """`record` with the card written from a fresh read. Only for a try before which no card can stand: one that may
    stand is asked again with its own words. NotAsked when no card can name the thing any more."""
    try:
        seen = owner_target.read(call, record["act"], record["agent"], record["owner"], record.get("bound"))
        if record["act"]["do"] == "send" and not owner_target.sends_as_written(call, seen.bound["room"]):
            raise owner_question.NotAsked(FORMATS)
    except (owner_target.Gone, owner_target.Unreadable) as e:
        raise owner_question.NotAsked(NOT_FOUND, str(e)) from None
    except owner_target.Unfit as e:
        raise owner_question.NotAsked(NO_CHAT if isinstance(e, owner_target.NoChat) else NOT_SHOWN, str(e)) from None
    except owner_target.Refused as e:
        raise owner_question.NotAsked(str(e)) from None
    if record["act"].get("new_name", "") == seen.bound.get("title"):
        raise owner_question.NotAsked("the page already has that name")
    if equal_open(host, tid, record, seen):
        raise owner_question.AlreadyAsked()
    record = {**record, "facts": seen.facts, "bound": seen.bound, **words(record, seen.facts, time.time())}
    record.pop("arguments", None)
    return {**record, "arguments": owner_question._arguments(record)}


def request(host: owner_question.Host, tid: str, headers: dict, message: str, answer: str,
            askers: str = OWNER_AND_COLLABORATORS, dm: str = "") -> Request:
    """Take the block out of `answer` and put it to the owner. One task has one question. `dm`: the agent's DM with its
    owner as this Sparrow last read it, "" when it has read none."""
    got = split_owner_ask(answer)
    if got.words is None and not got.problem:
        return Request(answer)
    if owner_question.only_read(host, tid):     # nor is its room told
        return Request(got.body, why=watched_tasks.REFUSED)
    if got.problem or not switched_on(host):
        return Request(got.body, line=NO_CARD, why=got.problem or f"{SWITCH} is not set")
    if why := may_ask(headers, askers):
        return Request(got.body, line=NOT_ASKED, why=why)
    owner = task_io.turn_policy(headers, allow_non_owner=True).kind == task_io.OWNER
    try:
        if not owner and "ask-owner]" in " ".join(message.split()).lower():
            raise NoCard("the asker's message holds such a block itself")
        act, earlier = wanted(got.words), task_hold.read_ask(host.result_dir, tid)
        if earlier is not None and earlier.get("act") != act:
            return Request(got.body, True, OTHER, "one task has one question")
        if earlier is None and not owner and (limit := task_hold.admit_ask(
                host.result_dir, tid, headers.get("user_id") or "", PER_DAY, OPEN_EACH, OPEN_ALL)):
            return Request(got.body, line=LIMITS[limit], why=f"the limit of question cards is reached ({limit})")
        record = owner_question.ensure(host, tid, {}, dm, about=lambda two: {
            "act": act, "asker": who_asks(headers, two["agent"]), "message": shown(message, MESSAGE_MAX), "cards": 1,
            "by": headers.get("user_id") or "", "asked_in": headers.get("source_room_id") or headers.get("channel_id") or "",
            **({} if owner else {"sender_key": task_hold.sender_key(headers.get("user_id") or "")})})
    except NoCard as e:
        return Request(got.body, line=TEXT_LAST if isinstance(e, TextNotLast) else NO_CARD, why=str(e))
    except owner_question.NotAsked as e:
        return Request(got.body, line=owner_question.not_asked_line("", e).strip(), why=str(e))
    except agent_actions.ActionError as e:
        record = task_hold.read_ask(host.result_dir, tid)
        if record is None:
            return Request(got.body, line=owner_question.not_asked_line("", owner_question.NotAsked(NOT_FOUND)).strip(), why=str(e))
        return Request(got.body, True, UNCONFIRMED if owner_question.may_stand(record) else LATER, str(e))
    return Request(got.body, True, ASKED if record["state"] != "unknown" else UNCONFIRMED)
