"""Whether a person whose ask an agent took up and dropped is told so, and in which words.

Every doubt answers no: a line nobody needed is worse than the silence it replaces.
"""
from __future__ import annotations

LINE = "I took this up but have no final answer on record. If you're still missing something, please ask again."
PAGE = 100


def owes_line(headers: dict) -> bool:
    """Only a message in a DM, or one that named the agent: nobody waits on anything else."""
    if headers.get("mentions_you") == "true":
        return True
    return headers.get("channel_kind") == "dm" and not headers.get("event_type")


def said_nothing_since(messages, me: str, ask: str, root: "str | None", dm: bool) -> bool:
    """True only when the page holds the ask and nothing of the agent's after it that could be its answer:
    in a DM any post, in a room any post that is not plainly in another conversation."""
    if not (me and ask and isinstance(messages, list) and all(isinstance(m, dict) for m in messages)):
        return False
    asked = next((m.get("ts") for m in messages if m.get("event_id") == ask), None)
    if type(asked) not in (int, float) or any(type(m.get("ts")) not in (int, float) for m in messages):
        return False
    here = {ask, root} - {None}
    here |= {m.get("event_id") for m in messages if m.get("thread_root") in here}
    for m in messages:
        if m.get("sender") != me or m["ts"] < asked:
            continue
        reply, thread = m.get("in_reply_to"), m.get("thread_root")
        elsewhere = thread not in here if thread else bool(reply) and reply not in here
        if dm or not elsewhere:
            return False
    return True
