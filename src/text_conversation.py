#!/usr/bin/env python3
"""An owner's private text conversation on a bridge that has no cards: who may ask there, and a later
message back to it.

`may_act(headers)` reads a task's own headers: the owner only (`access_tier: owner` with no
`collaborator`; a task with no tier is refused on every bridge), in a private conversation only, and
never a task that came through s.space, where cards answer. `say(workspace, room, body, operation_id)`
is how a detached worker that was given a `text:<source>` address in place of a room tells its outcome:
one proactive message addressed to that bridge. It answers None for a room, so the caller posts there
as it always did. Only a bridge a proactive message can be addressed to has an address (`OUTCOME_SOURCES`).

Standard library and src/ only; it names no skill.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from workspace_default import resolve_workspace

# A conversation with no cards, as a worker is given it in place of a room: "text:<source>".
TEXT = "text:"
SOURCES = ("telegram", "discord", "slack", "chat", "voice")
# The bridges a later message can be addressed to; elsewhere it could reach another conversation.
OUTCOME_SOURCES = ("telegram", "discord", "slack")
SPACE_SOURCES = ("ag2space",)
# The line a worker answers with at once is the task's own answer, so it is not sent a second time.
ANSWERED_BY_TASK = ":switching"


def address(source: str) -> str:
    return TEXT + source


def is_address(room) -> bool:
    return isinstance(room, str) and room.startswith(TEXT) and room[len(TEXT):] in OUTCOME_SOURCES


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


def say(workspace: Optional[Path], room: str, body: str, operation_id: str = "", now=time.time) -> Optional[dict]:
    """A post to a `text:` address, as one proactive message on that bridge; None for a room (the
    caller posts there). The answer has a room post's shape, with no event."""
    if not is_address(room):
        return None
    if operation_id.endswith(ANSWERED_BY_TASK):
        return {"status": "posted", "event_id": ""}
    import proactive_routing
    import result_publish
    name = proactive_routing.proactive_filename(f"switch-{int(now() * 1000)}", room[len(TEXT):])
    try:
        result_publish.publish_text(Path(workspace or resolve_workspace()) / "results" / name, body.rstrip("\n") + "\n")
    except result_publish.PublishedUnconfirmed:
        pass
    except OSError as e:
        return {"status": "failed", "why": f"the message could not be written ({type(e).__name__})"}
    return {"status": "posted", "event_id": ""}
