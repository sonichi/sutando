#!/usr/bin/env python3
# DEPRECATION NOTICE: room ops is being replaced by the AG2 Space MCP; use its room Actions.
# Kept only as the fallback when the MCP is unreachable (see SKILL.md).
"""room-ops · react — add / remove an agent's reaction on a room event.

Native m.reaction add (`react`) + redact (`unreact`) — the Discord auto-react
instant-ack parity (🫡 on receipt, ✅/⚠️ on done/fail). The event is typically
the task's source_message_id. Gateway-only; membership enforced gateway-side.

Emoji convention (owner-finalized): 🫡 = task acknowledged (accepted into the
queue), 👀 = event merely OBSERVED. "received" is a task-ack, so it is 🫡 — 👀
belongs to ambient observation (events_acceptance.OBSERVE_REACTION) and must
not double as the receipt ack, which is the collision this convention retires.
"""
from __future__ import annotations

import os

from _gateway import gate_allows, load_gate, gateway, http_json, quote, write
import write_outcome

ACK = {"received": "🫡", "working": "⏳", "done": "✅", "fail": "⚠️"}


def _result(ok, *, room_id=None, event_id=None, key=None, reason=None):
    return {"ok": bool(ok), "room_id": room_id, "event_id": event_id, "key": key, "reason": reason,
            "state": write_outcome.DONE if ok else write_outcome.NOT_SENT}


def _op(verb, room_id, event_id, key, agent_mxid, gate):
    agent_mxid = agent_mxid or os.environ.get("AGENT_MXID")
    if not room_id or not event_id or not key:
        return _result(False, room_id=room_id, event_id=event_id, key=key,
                       reason="room_id, event_id and key are all required")
    gate = load_gate() if gate is None else gate
    if not gate_allows(agent_mxid, room_id, gate):
        return _result(False, room_id=room_id, event_id=event_id, key=key,
                       reason=f"client gate denied for {agent_mxid}")
    base, headers = gateway(room_id)
    if not base:
        return _result(False, room_id=room_id, event_id=event_id, key=key,
                       reason="no gateway configured")
    url = f"{base}/v1/rooms/{quote(room_id)}/{verb}"
    got, told = write(lambda: http_json("POST", url, headers, {"event_id": event_id, "key": key}),
                      "`read` shows a message's reactions", harmless=True, proof=bool)
    # What `unreact` was for: the first try took it, or there was none. The server says so with a 502.
    if verb == "unreact" and "no matching reaction" in got.why.lower():
        return _result(True, room_id=room_id, event_id=event_id, key=key, reason=got.why)
    return {**_result(got.done, room_id=room_id, event_id=event_id, key=key), **told}


def react(room_id, event_id, key, agent_mxid=None, *, gate=None):
    return _op("react", room_id, event_id, key, agent_mxid, gate)


def unreact(room_id, event_id, key, agent_mxid=None, *, gate=None):
    return _op("unreact", room_id, event_id, key, agent_mxid, gate)
