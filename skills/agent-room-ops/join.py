#!/usr/bin/env python3
# DEPRECATION NOTICE: room ops is being replaced by the AG2 Space MCP; use its room Actions.
# Kept only as the fallback when the MCP is unreachable (see SKILL.md).
"""room-ops · join: says that an agent can't join a room by itself. The server refuses it, so nothing is sent."""
from __future__ import annotations

import write_outcome

REFUSAL = ("an agent can't join a room by itself: somebody in the room has to invite it, or its owner has to bring it "
           "in; nothing was sent")


def join_room(room_id, agent_mxid=None, *, gate=None):
    return {"ok": False, "room_id": room_id, "reason": REFUSAL, "state": write_outcome.REFUSED}
