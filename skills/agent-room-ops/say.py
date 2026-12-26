#!/usr/bin/env python3
# DEPRECATION NOTICE: room ops is being replaced by the AG2 Space MCP; use its room Actions.
# Kept only as the fallback when the MCP is unreachable (see SKILL.md).
"""room-ops · say — post a plain message into a room, addressed to nobody.

`mention` already reaches `op:message`, but it welds a resolved mxid onto the
front of every body so the peer's `is_mention` matcher fires. That makes it the
wrong tool for a status line, an answer to the room, or anything a reader should
see without someone being pinged — and it was the only subcommand that could post
text at all, so "post without mentioning" was unreachable rather than disallowed.

`say` posts the body verbatim and sends no `mentions`. The client gate is applied
exactly as `mention` applies it: a room this agent may not post into is refused
here too.
"""
from __future__ import annotations

import json
import os

from _gateway import account_refusal, gate_allows, load_gate, gateway, http_json, degrade_reason_from, redirected, HTTPError, URLError
import receipt as _receipt
from relations import RelationError, relation_fields


def _result(ok, *, room_id=None, event_id=None, reason=None, state=None):
    return {"ok": bool(ok), "room_id": room_id, "event_id": event_id,
            "reason": reason, "state": state or (_receipt.CONFIRMED if ok else _receipt.FAILED)}


# Fields of the message itself: in extra_content they mean a whole wrapper was passed.
RESERVED_EXTRA_KEYS = ("body", "msgtype", "room", "extra_content", "formatted_body", "format")


def extra_content_problem(extra) -> str | None:
    """Why `extra` cannot ride as extra_content, or None when it can."""
    if not isinstance(extra, dict):
        return "extra_content must be a JSON object"
    reserved = [k for k in RESERVED_EXTRA_KEYS if k in extra]
    if reserved:
        return (f"extra_content carries {', '.join(reserved)} at the top level; those belong to "
                "the message, not its extra content. Pass only the extra_content object itself")
    if "space.ag2." in extra:
        return ('extra_content has the bare key "space.ag2."; a card key names its card, '
                "like space.ag2.collab.doc.summon")
    nested = _misplaced_card(extra)
    if nested:
        return (f"extra_content has a space.ag2.* key at {nested}, under a key that is not a "
                "card; a card must sit at the top level of extra_content or no client renders it")
    return None


def is_card_key(key) -> bool:
    """A space.ag2.* key that names something after the prefix."""
    return isinstance(key, str) and key.startswith("space.ag2.") and len(key) > len("space.ag2.")


def _misplaced_card(extra: dict) -> str | None:
    """Path of a space.ag2.* key under a top-level key that is not a card. A card (a named
    space.ag2.* key whose value is an object) is never inspected: its sub-keys are its own."""
    for k, v in extra.items():
        if is_card_key(k) and isinstance(v, dict):
            continue
        found = _first_card_key(v, f"extra_content[{json.dumps(k, ensure_ascii=False)}]")
        if found:
            return found
    return None


def _first_card_key(value, path: str) -> str | None:
    items = value.items() if isinstance(value, dict) else \
        enumerate(value) if isinstance(value, list) else ()
    for k, v in items:
        here = f"{path}[{json.dumps(k, ensure_ascii=False)}]"
        if isinstance(k, str) and k.startswith("space.ag2."):
            return here
        found = _first_card_key(v, here)
        if found:
            return found
    return None


def _a2ui_card(raw):
    """Validated buttons card from SUTANDO_WORKER_A2UI (JSON). The client
    renders {type:"buttons"} and a tap sends the option's action as a message."""
    if not raw:
        return None
    try:
        card = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(card, dict) or card.get("type") != "buttons":
        return None
    opts = card.get("options")
    if not (isinstance(opts, list) and opts and all(
            isinstance(o, dict) and isinstance(o.get("label"), str)
            and isinstance(o.get("action"), str) for o in opts)):
        return None
    return {"version": "0.9", "type": "buttons",
            "prompt": str(card.get("prompt") or ""),
            "options": [{"label": o["label"], "action": o["action"]} for o in opts]}


def say(message: str, room_id: str, agent_mxid: str | None = None, gate=None,
        *, reply_to: str | None = None, worker: str | None = None,
        extra_content: dict | None = None, thread_root: str | None = None) -> dict:
    """Post `message` into `room_id` verbatim, mentioning no one.

    `reply_to` cites the message being replied to; the post stays in the main
    timeline. `thread_root` puts it in that message's thread instead. See
    relations.relation_fields.

    `extra_content` rides on the event beside the body: a protocol payload a
    client renders (a document comment's anchor, say). The gateway keeps only
    `space.ag2.*` keys, so a reserved Matrix key cannot be smuggled through it.
    A wrapper-shaped or nested payload is refused here (extra_content_problem):
    the gateway would drop it silently and the post would land as plain prose.

    Returns {ok, room_id, event_id, reason, state}. Refuses before any network call, with state
    `not_sent`, when the room is missing, the body is empty, or the client gate denies the room.
    """
    if not room_id:
        return _result(False, room_id=room_id, state=_receipt.NOT_SENT, reason="room_id required")
    # An empty body is a no-op post that still lands as a room event; refusing is
    # cheaper than asking a reader to interpret a blank line.
    if not message or not message.strip():
        return _result(False, room_id=room_id, state=_receipt.NOT_SENT, reason="message required")

    if extra_content is not None:
        problem = extra_content_problem(extra_content)
        if problem:
            return _result(False, room_id=room_id, state=_receipt.NOT_SENT, reason=problem)

    # Before the gate and the network: a bad event id is the caller's typo, and
    # posting it unrelated would cite the wrong message silently.
    try:
        rel = relation_fields(reply_to=reply_to, thread_root=thread_root)
    except RelationError as e:
        return _result(False, room_id=room_id, state=_receipt.NOT_SENT, reason=str(e))

    if agent_mxid is None:
        agent_mxid = os.environ.get("AGENT_MXID")

    gate = load_gate() if gate is None else gate
    if not gate_allows(agent_mxid, room_id, gate):
        return _result(False, room_id=room_id, state=_receipt.NOT_SENT, reason=f"client gate denied for {agent_mxid}")

    refused = account_refusal(room_id, message, extra_content, _a2ui_card(os.environ.get("SUTANDO_WORKER_A2UI")))
    if refused:
        return _result(False, room_id=room_id, state=_receipt.NOT_SENT, reason=refused)

    base, headers = gateway(room_id)
    if not base:
        return _result(False, room_id=room_id, state=_receipt.NOT_SENT, reason="no gateway configured")

    try:
        # No `mentions` key: `say` must not ping. A body carrying an mxid the
        # caller wrote is theirs; this function never prepends one.
        if worker is None:
            worker = os.environ.get("SUTANDO_WORKER_ID") or (
                f"worker-{os.environ.get('SUTANDO_WORKER_SEAT') or os.environ['SUTANDO_CORE_ID']}"
                if os.environ.get("SUTANDO_WORKER_SEAT") or os.environ.get("SUTANDO_CORE_ID") else None)
        # The client renders attribution from this per-event stamp; a direct
        # post self-declares its worker, and optionally its color.
        _color = (os.environ.get("SUTANDO_WORKER_ACCENT")
                  or os.environ.get("SUTANDO_WORKER_COLOR"))  # COLOR: one-release alias
        _stripe = os.environ.get("SUTANDO_WORKER_STRIPE")
        _attn = os.environ.get("SUTANDO_WORKER_ATTENTION") == "1"
        _style = os.environ.get("SUTANDO_WORKER_STYLE")
        _styles = ("stripe", "highlight", "none")
        _w = ({"id": worker,
               **({"color": _color} if _color else {}),
               **({"stripe": _stripe != "0"} if _stripe in ("0", "1") else {}),
               **({"style": _style} if _style in _styles else {}),
               **({"attention": True} if _attn else {})}
              if worker else None)
        _extra = {"space.ag2.worker": _w} if _w else {}
        _card = _a2ui_card(os.environ.get("SUTANDO_WORKER_A2UI"))
        if _card:
            _extra["space.ag2.a2ui"] = _card
        if extra_content:
            _extra.update(extra_content)
        stamp = {"extra_content": _extra} if _extra else {}
        _status, parsed = http_json(
            "POST", f"{base}/v1/room", headers,
            {"op": "message", "room_id": room_id, "body": message, **rel, **stamp},
        )
    except HTTPError as e:
        unclear = redirected(e, "look in the room (`read`) before you send it again")
        if unclear:
            return _result(True, room_id=room_id, reason=unclear, state=_receipt.UNCONFIRMED)
        return _result(False, room_id=room_id, reason=degrade_reason_from(e, write=True))
    except (URLError, TimeoutError) as e:
        return _result(False, room_id=room_id, reason=f"network error: {e}")
    # Shared with mention via receipt.classify — one reading of the envelope.
    # UNCONFIRMED stays ok:true so a caller does not re-send a delivered message.
    state, event_id, reason = _receipt.classify(parsed)
    return _result(True, room_id=room_id, event_id=event_id, reason=reason, state=state)
