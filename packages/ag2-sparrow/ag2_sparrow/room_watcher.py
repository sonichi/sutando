"""Quiet watching for an engine that has no playbook for it: the bridge reads a watched message itself.

Off unless SPARROW_ROOM_WATCH=1. A message that is only read (agent_triggers.read_only_message) then never
becomes a task file, so no engine is woken, nothing is charged and nothing can be posted in the room. Rules in
code decide whether somebody is looking for the owner (room_observe.owner_watch_reason); if so the owner gets a
note in their DM, with room_observe's limits. An agent's message counts only when it mentions the owner.

A note is not sent when it is already answered: the first one of a room waits SETTLE_S, and an item goes when
the owner writes in that room, or somebody else replies to that very message, before then. Nothing else is an
answer: not other talk in its thread, not an edit, not what the owner wrote before the question was asked, by
the server's time of both, however late or often it is delivered. If unsure, the note goes.

Fails closed: `take` raises when it cannot keep an item, and the bridge then leaves the message unserved.
"""
from __future__ import annotations

import calendar
import time
from typing import Callable, NamedTuple

from . import agent_triggers, local_task_protocol, owner_notice, room_observe

SETTLE_S = 120
EXCERPT_MAX = 200


class Watcher(NamedTuple):
    """`names`: what the owner is called, beside the first part of their id. `clean` takes credentials out of
    a text; `link` is (room, event) -> the message's link."""
    home: owner_notice.Home
    owner: str
    names: tuple
    clean: "Callable[[str], str]"
    link: "Callable[[str, str], str]"


def owner_names(value: "str | None") -> tuple:
    """SPARROW_OWNER_NAMES, separated by commas; a name also counts by its first word."""
    whole = [" ".join(n.split()) for n in str(value or "").split(",") if n.strip()]
    return tuple(dict.fromkeys([*whole, *(n.split(" ")[0] for n in whole)]))


def words_of(task: dict) -> str:
    """The sender's own words, on one line, without what they quote."""
    return " ".join(local_task_protocol.reply_action_text(str(task.get("task") or "")).split())


def written_at(task: dict) -> "int | None":
    """The server's time of a served message, in seconds; None when it does not say. A re-serve keeps it."""
    try:
        return calendar.timegm(time.strptime(str(task.get("timestamp") or ""), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def _is_agent(mxid: str) -> bool:
    return mxid.split(":", 1)[0].endswith(".agent")


def answered(w: Watcher, task: dict, now: float) -> None:
    """Every room message passes here: what it answers is no longer waiting for the owner."""
    room, sender = str(task.get("channel_id") or ""), str(task.get("user_id") or "")
    about, written = str(task.get("reply_to_event") or ""), written_at(task)
    if not (room and sender) or task.get("replaces_event_id"):
        return
    if sender == w.owner and written is not None:
        room_observe.drop(w.home, room, lambda item: item.get("event") == about
                          or (item.get("written") is not None and item["written"] < written), now)
    elif about:
        room_observe.drop(w.home, room, lambda item: item["event"] == about and item.get("from") not in ("", sender), now)


def take(w: Watcher, task: dict, headers: dict, now: float) -> str:
    """Read one message that is only read. Returns why it was kept for the owner, or ""."""
    if not agent_triggers.observed_message(headers):
        return ""       # a watch_mode this engine does not know: nobody is told
    room, event = (str(task.get(k) or "") for k in ("channel_id", "source_message_id"))
    said, sender = words_of(task), str(task.get("user_id") or "")
    named = task.get("mentions")
    if isinstance(named, list):
        named = ", ".join(str(m.get("id") if isinstance(m, dict) else m) for m in named)
    facts = {**headers, "user_id": sender, "mentions": str(named or ""), "replied_to": str(task.get("replied_to") or "")}
    why = room_observe.owner_watch_reason(facts, str(task.get("task") or ""), w.owner, w.names) or ""
    if not (why and room and event) or (_is_agent(sender) and why != "owner_mentioned"):
        return ""
    if not room_observe.bind(w.home, room, event, w.owner, now):
        return ""       # it was read for another owner first, or the owner has just changed
    label = " ".join(w.clean(str(task.get("sender_name") or "")).split())[:120]
    room_observe.enqueue(w.home, room, {
        "event": event, "reason": why, "summary": _excerpt(w.clean(said)), "sender": label or "Someone", "from": sender,
        "room_name": " ".join(w.clean(str(task.get("room_name") or "")).split())[:80], "link": w.link(room, event),
        "at": now, "written": written_at(task), "owner": w.owner}, now)
    return why


def _excerpt(said: str) -> str:
    return f"“{said if len(said) <= EXCERPT_MAX else said[:EXCERPT_MAX - 1].rstrip() + '…'}”"


def title(items: list) -> str:
    where = next((i["room_name"] for i in items if i.get("room_name")), "") or "a room you have me watch"
    if len(items) == 1:
        return f"{items[0]['sender']} is looking for you in {where}"
    return f"{len(items)} messages for you in {where}"


def send_due(w: Watcher, now: float) -> None:
    """Ask after the notes on their way, then hand over each room's due batch."""
    room_observe.settle(w.home, None, now)
    for batch in room_observe.flush(w.home, None, room_observe.DM_WINDOW, now, settle_s=SETTLE_S):
        room_observe.deliver(w.home, batch["claim"], title(batch["items"]), now)
