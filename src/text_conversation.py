#!/usr/bin/env python3
"""An owner's private text conversation on a bridge that has no cards: who may ask there, and a later
message back to it.

`may_act(headers)` reads a task's own headers: the owner only (`access_tier: owner` with no
`collaborator`; a task with no tier is refused on every bridge), in a private conversation only, and
never a task that came through s.space, where cards answer. `say(workspace, room, body, operation_id)`
is how a detached worker that was given a `text:<source>[:<task id>]` address in place of a room tells
its outcome: one proactive message addressed to that bridge. With a task id it first waits, REPLY_WAIT_S
at most, until that task's own reply has been delivered (its result is in the archive, where the bridge
moves it after sending), so the outcome never arrives before the reply; after the wait it is sent anyway. It answers None for a room, so the caller posts there
as it always did. Only a bridge a proactive message can be addressed to has an address (`OUTCOME_SOURCES`).

Standard library and src/ only; it names no skill.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from workspace_default import resolve_workspace

# A conversation with no cards, as a worker is given it in place of a room: "text:<source>[:<task id>]".
TEXT = "text:"
SOURCES = ("telegram", "discord", "slack", "chat", "voice")
# The bridges a later message can be addressed to; elsewhere it could reach another conversation.
OUTCOME_SOURCES = ("telegram", "discord", "slack")
SPACE_SOURCES = ("ag2space",)
# The line a worker answers with at once is the task's own answer, so it is not sent a second time.
ANSWERED_BY_TASK = ":switching"
REPLY_WAIT_S, REPLY_POLL_S = 90, 1


def address(source: str, task_id: str = "") -> str:
    return TEXT + source + (f":{task_id}" if task_id else "")


def parts(room) -> tuple:
    """(source, task id) of a `text:` address, ("", "") for anything else; the id may be empty."""
    import local_task_protocol as ltp
    if not isinstance(room, str) or not room.startswith(TEXT):
        return "", ""
    source, sep, task_id = room[len(TEXT):].partition(":")
    if source not in OUTCOME_SOURCES or (sep and not ltp.valid_archive_lookup_id(task_id)):
        return "", ""
    return source, task_id


def is_address(room) -> bool:
    return bool(parts(room)[0])


def reply_delivered(workspace: Path, task_id: str) -> bool:
    """Whether the task's own reply is out: its result is archived, which the bridge does after sending."""
    import local_task_protocol as ltp
    return ltp.find_archived_result(Path(workspace) / "results", task_id) is not None


def wait_for_reply(workspace: Path, task_id: str, sleep=time.sleep, clock=time.monotonic) -> bool:
    """Wait until the task's reply is delivered, REPLY_WAIT_S at most; False when the wait ran out or the
    archive could not be read, and the caller sends its message all the same."""
    deadline = clock() + REPLY_WAIT_S
    while True:
        try:
            if reply_delivered(workspace, task_id):
                return True
        except Exception:  # noqa: BLE001 - an unreadable archive must not cost the owner the outcome
            return False
        if clock() >= deadline:
            return False
        sleep(REPLY_POLL_S)


def is_private(headers) -> bool:
    """Whether the task's conversation is the owner's alone, by what its own bridge wrote."""
    source = str(headers.get("source") or "").strip()
    channel = str(headers.get("channel_id") or "").strip()
    if source == "telegram":
        chat = str(headers.get("chat_id") or "").strip()
        return chat.isdigit()      # a group's id is negative
    if source == "discord":
        return (headers.get("channel_name") or "").strip() == "DM" and (headers.get("guild_name") or "").strip() == "DM"
    if source == "slack":
        return channel.startswith("D")
    if source == "chat":
        return channel == "local-chat"
    if source == "voice":
        return channel == "local-voice"
    return False


def may_act(headers) -> dict:
    """{ok} for the owner in a private conversation that has no cards; else {ok: False, why} with
    `why` one of "cards" (s.space answers it), "source", "not_owner" (with `tier`) or "room"."""
    import card_words
    import local_task_protocol as ltp
    source = str(headers.get("source") or "").strip()
    if source in SPACE_SOURCES or str(headers.get("channel_kind") or "").strip():
        return {"ok": False, "why": "cards"}
    if source not in SOURCES:
        return {"ok": False, "why": "source"}
    tier = ltp.canonical_access_tier(headers.get("access_tier"))
    if tier != "owner" or str(headers.get("collaborator") or "").strip():
        return {"ok": False, "why": "not_owner", "tier": card_words.sender_tier(headers) or "guest"}
    if not is_private(headers):
        return {"ok": False, "why": "room"}
    return {"ok": True, "source": source}


def say(workspace: Optional[Path], room: str, body: str, operation_id: str = "", now=time.time,
        sleep=None, clock=None) -> Optional[dict]:
    """A post to a `text:` address, as one proactive message on that bridge; None for a room (the
    caller posts there). The answer has a room post's shape, with no event."""
    source, task_id = parts(room)
    if not source:
        return None
    if operation_id.endswith(ANSWERED_BY_TASK):
        return {"status": "posted", "event_id": ""}
    import proactive_routing
    import result_publish
    workspace = Path(workspace or resolve_workspace())
    if task_id:
        wait_for_reply(workspace, task_id, sleep or time.sleep, clock or time.monotonic)
    name = proactive_routing.proactive_filename(f"switch-{int(now() * 1000)}", source)
    try:
        result_publish.publish_text(workspace / "results" / name, body.rstrip("\n") + "\n")
    except result_publish.PublishedUnconfirmed:
        pass
    except OSError as e:
        return {"status": "failed", "why": f"the message could not be written ({type(e).__name__})"}
    return {"status": "posted", "event_id": ""}
