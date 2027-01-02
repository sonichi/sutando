"""Whether a person whose ask an agent took up and dropped is told so, and in which words.

Every doubt answers no: a line nobody needed is worse than the silence it replaces.
"""
from __future__ import annotations

LINE = "I took this up but have no final answer on record. If you're still missing something, please ask again."
PAGE, PAGES = 200, 5        # how far back the ask is looked for: a stall is noticed up to two hours late
READ_S = 15                   # for every room read in one pass, however many asks were dropped


def owes_line(headers: dict) -> bool:
    """Only a message in a DM, or one that named the agent: nobody waits on anything else."""
    if headers.get("mentions_you") == "true":
        return True
    return headers.get("channel_kind") == "dm" and not headers.get("event_type")


def _links(m: dict) -> list:
    return [e for e in (m.get("in_reply_to"), m.get("thread_root")) if e]


def _conversation(messages: list, ask: str, root: "str | None") -> set:
    """Every message joined to the ask by replies and threads, followed both ways until none is added."""
    near: dict = {}
    for m in messages:
        for e in _links(m):
            near.setdefault(e, set()).add(m.get("event_id"))
            near.setdefault(m.get("event_id"), set()).add(e)
    seen, todo = set(), [e for e in (ask, root) if e]
    while todo:
        e = todo.pop()
        if e not in seen:
            seen.add(e)
            todo.extend(near.get(e, ()))
    return seen


def said_nothing_since(messages, me: str, ask: str, root: "str | None", dm: bool) -> bool:
    """True only when the messages hold the ask and nothing of the agent's after it that could be its answer.
    In a DM any post could be. In a room, any but one plainly elsewhere: in another conversation, where what it
    replies to is here to be read (a thread that began before these messages is another), and not an answer to
    something the asker wrote since."""
    if not (me and ask and isinstance(messages, list) and all(isinstance(m, dict) for m in messages)):
        return False
    if any(type(m.get("ts")) not in (int, float) for m in messages):
        return False
    by_id = {m.get("event_id"): m for m in messages}
    if ask not in by_id:
        return False
    asker, asked = by_id[ask].get("sender"), by_id[ask]["ts"]
    here = _conversation(messages, ask, root)
    for m in messages:
        if m.get("sender") != me or m["ts"] < asked or m.get("event_id") == ask:
            continue
        reply, links = m.get("in_reply_to"), _links(m)
        if dm or not links or m.get("event_id") in here or (reply and reply not in by_id):
            return False
        if any(by_id[e].get("sender") == asker and by_id[e]["ts"] >= asked for e in links if e in by_id):
            return False
    return True
