#!/usr/bin/env python3
# DEPRECATION NOTICE: room ops is being replaced by the AG2 Space MCP; use its room Actions.
# Kept only as the fallback when the MCP is unreachable (see SKILL.md).
"""room-ops · mention — @-mention another agent reliably, by friendly handle.

The whole point: an agent should never hand-craft a peer's mxid (and get it wrong,
or forget it — the single most-repeated delivery failure). Give `mention` a handle
("qingyun-001", a label, or the name the room shows — "Bassil's Sutando") and a
message; it resolves the one canonical mxid — the live /v1/agents directory
first (narrowed to the room's members when it over-matches), then the broker's
room-scoped resolver, then the room's own member list — and posts an
op:message with that mxid leading the body plus `mentions:[mxid]`.
The broker routes on the mxid either way: it stamps `mentions` into `m.mentions`,
and a member's FULL mxid in the plain body is matched as a whole token,
auto-mentioned and rendered as a pill — so the peer is actually triggered and a
human reading the room sees who was asked. A short @handle without :server is
never linked and must not be relied on.

Ambiguity never posts: two candidates from any source is a refusal carrying the
candidate list, because mentioning the wrong agent is worse than mentioning
nobody. `build_body` (pure) is separated from the network post so the
mention-construction is unit-tested without a gateway.
"""
from __future__ import annotations

import os
import re
from urllib.parse import unquote

from _gateway import account_refusal, gate_allows, load_gate, gateway, http_json, degrade_reason_from, redirected, HTTPError, URLError
from resolve import resolve_user, match_member, resolve_in_room, slug_handle, is_ambiguous
import receipt as _receipt
from relations import RelationError, relation_fields


def _result(ok, *, room_id=None, mxid=None, event_id=None, candidates=None, reason=None,
            resolved_by=None, posted=None):
    # `resolved_by` names the source that produced `mxid` OR refused the handle —
    # directory | directory+room | broker | room — so both are traceable.
    # `posted`: False = refused before any send, True = sent, None = sent with unknown outcome.
    return {"ok": bool(ok), "room_id": room_id, "mxid": mxid, "event_id": event_id,
            "candidates": candidates or [], "reason": reason, "resolved_by": resolved_by,
            "posted": posted}


# One address at the start of a text, plain or as a Markdown link to it, with the colon, comma or dash after it.
_LEAD_ADDRESS = re.compile(
    r"(?:(?P<plain>@[^\s:@()\[\]<>]+:(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]*[A-Za-z0-9])(?::[0-9]{1,5}(?![0-9]))?)"
    r"|\[[^\[\]\n]*\]\((?:https?://matrix\.to/\#/)?(?P<link>(?:@|%40)[^\s()?]+)(?:\?[^\s()]*)?\))"
    r"(?:\s*[:,\u2013\u2014-]?(?=\s|$)|\s*[\uff1a\uff0c])\s*", re.IGNORECASE)


def _starts_with(mxid: str, message: str) -> bool:
    """Whether `mxid` is among the addresses `message` starts with."""
    at = 0
    while found := _LEAD_ADDRESS.match(message, at):
        if unquote(found["plain"] or found["link"]).lower() == mxid.lower():
            return True
        at = found.end()
    return False


def build_body(mxid: str, message: str) -> str:
    """Compose the room message so the mention actually triggers the peer.

    The mxid LEADS the body: `is_mention` matches the peer's localpart as a
    whole token, and a leading mxid is unambiguous + reads as a directed ask.
    An em dash separates it from the message when there is one. A message that
    already starts with it, alone or among other addresses, stays as written.
    """
    message = (message or "").strip()
    if _starts_with(mxid, message):
        return message
    return f"{mxid} — {message}" if message else mxid


_UNREAD = object()   # the roster was not fetched yet (None = fetched and unreadable)


def _read_roster(room_id: str, agent_mxid: str | None) -> "list | None":
    """The room's members ({user_id, display_name, kind}); None when unreadable.

    `members` is imported lazily: it reaches the network, and the directory
    path must not pay for it. A failed import or read is None — "could not
    look", never "nobody is there" — so the caller keeps its own reason.
    """
    try:
        from members import room_members
    except ImportError:
        return None
    read = room_members(room_id, agent_mxid)
    if not read.get("ok"):
        return None
    return read.get("members") or []


def _narrow_to_room(res: dict, handle: str, roster: list) -> dict:
    """An ambiguous directory answer, narrowed to the candidates in the room.

    Measured live 2026-09-11: an owner with several agent identities has the
    directory over-match "Bassil's Sutando" against 13 stale `sutando-…` ids,
    while the room being posted to holds exactly one of them — and `mention`
    refused as "ambiguous — 13" although the broker and the roster both
    resolved it. Membership narrows, never widens: exactly one candidate
    present resolves (`resolved_by: "directory+room"`); two or more present
    stay a refusal carrying just those; none present leaves the directory's
    list untouched for the room-scoped sources to answer instead.
    """
    present = set()
    for m in roster or []:
        present.add(str((m.get("user_id") or m.get("id") or "") if isinstance(m, dict) else (m or "")))
    kept = [c for c in res.get("candidates") or [] if c in present]
    if len(kept) == 1:
        return {"ok": True, "mxid": kept[0], "candidates": [], "reason": None,
                "resolved_by": "directory+room"}
    if len(kept) > 1:
        return {**res, "candidates": kept, "resolved_by": "directory+room",
                "reason": f"ambiguous — {len(kept)} agents match {handle!r} in this room"}
    return {**res, "resolved_by": "directory"}


def _resolve_from_room(handle: str, room_id: str, agent_mxid: str | None,
                       *, roster=_UNREAD) -> "dict | None":
    """Second chance for `handle` inside the target room: broker, then roster.

    (a) The broker's `op: resolve_user` sees the room's display names, so it is
        asked first — with the handle as given, then (on a plain miss) with the
        platform's localpart spelling of it (`slug_handle`), since the broker
        normalises nothing. A hit resolves. An AMBIGUOUS answer is returned as
        the refusal it is: a second source could only turn "too many" into a
        guess, so it is never widened.
    (b) When the gateway has no such op (older broker), the broker found
        nobody, or the network failed, the member list is read — unless the
        caller already read it (`roster`: the list, or None for a read that
        failed and is not retried) — and matched with its display names,
        agents preferred on a tie.

    None when neither source could answer, so the caller keeps the directory's
    own reason rather than reporting a membership miss that never happened.
    """
    got = resolve_in_room(handle, room_id)
    if not got.get("ok") and not is_ambiguous(got) and not got.get("unsupported"):
        slug = slug_handle(handle)
        # The broker matches case-insensitively, so a case-only difference is
        # the same query and not worth a round trip.
        if slug and slug != (handle or "").strip().casefold():
            got = resolve_in_room(slug, room_id)
    if got.get("ok"):
        return {**got, "resolved_by": "broker"}
    if is_ambiguous(got):
        return {**got, "resolved_by": "broker"}

    if roster is _UNREAD:
        roster = _read_roster(room_id, agent_mxid)
    if roster is None:
        return None
    hit = match_member(handle, roster, prefer_agents=True)
    if hit.get("ok") or hit.get("candidates"):
        return {**hit, "resolved_by": "room"}
    return None


def mention(handle: str, message: str, room_id: str, agent_mxid: str | None = None,
            *, gate=None, agents: list | None = None,
            reply_to: str | None = None, thread_root: str | None = None) -> dict:
    """Resolve `handle` → mxid and post a triggering @-mention into `room_id`
    (inside the thread rooted at `thread_root` when given).

    Returns {ok, room_id, mxid, event_id, candidates, reason, resolved_by}. On
    an ambiguous handle it does NOT post — it returns ok:false + the candidate
    mxids so the caller disambiguates rather than mentioning the wrong agent.
    """
    agent_mxid = agent_mxid or os.environ.get("AGENT_MXID")
    if not room_id:
        return _result(False, room_id=room_id, reason="room_id required", posted=False)
    if not handle:
        return _result(False, room_id=room_id, reason="handle required", posted=False)

    # Validated before resolve/gate/network for the same reason as in `say`: a
    # mention citing the wrong event is worse than one that is refused.
    try:
        rel = relation_fields(reply_to=reply_to, thread_root=thread_root)
    except RelationError as e:
        return _result(False, room_id=room_id, reason=str(e), posted=False)

    res = resolve_user(handle, agents=agents)
    # A full mxid counts as the directory's answer: resolve_user short-circuits it.
    source = "directory"
    roster = _UNREAD
    if not res.get("ok") and res.get("candidates"):
        # Too many in the directory: who is actually in the room decides,
        # and the one roster read also serves the fallback below.
        roster = _read_roster(room_id, agent_mxid)
        if roster is not None:
            res = _narrow_to_room(res, handle, roster)
            source = res["resolved_by"]
    if not res.get("ok"):
        # /v1/agents lists only this account's own agents, so a peer agent in
        # the room resolves nowhere and the mention would be unreachable.
        room_res = _resolve_from_room(handle, room_id, agent_mxid, roster=roster)
        if room_res is not None:
            res, source = room_res, room_res.get("resolved_by")
    if not res.get("ok"):
        return _result(False, room_id=room_id, candidates=res.get("candidates"),
                       reason=res.get("reason") or "could not resolve handle",
                       resolved_by=source, posted=False)
    mxid = res["mxid"]

    gate = load_gate() if gate is None else gate
    if not gate_allows(agent_mxid, room_id, gate):
        return _result(False, room_id=room_id, mxid=mxid, resolved_by=source,
                       reason=f"client gate denied for {agent_mxid}", posted=False)

    refused = account_refusal(room_id, message)
    if refused:
        return _result(False, room_id=room_id, mxid=mxid, resolved_by=source, reason=refused, posted=False)

    base, headers = gateway(room_id)
    if not base:
        return _result(False, room_id=room_id, mxid=mxid, resolved_by=source,
                       reason="no gateway configured", posted=False)

    body = build_body(mxid, message)
    try:
        # `mentions` → m.mentions (broker, 2026-07-21); the mxid LEADING `body` is
        # the routing token AND the literal pilled for humans. Both stay — never move it.
        cid = os.environ.get("SUTANDO_WORKER_SEAT") or os.environ.get("SUTANDO_CORE_ID")
        worker = os.environ.get("SUTANDO_WORKER_ID") or (f"worker-{cid}" if cid else None)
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
        stamp = {"extra_content": {"space.ag2.worker": _w}} if _w else {}
        _status, parsed = http_json(
            "POST", f"{base}/v1/room", headers,
            {"op": "message", "room_id": room_id, "body": body, "mentions": [mxid], **rel, **stamp},
        )
    except HTTPError as e:
        unclear = redirected(e, "look in the room (`read`) before you send it again")
        if unclear:
            return _result(True, room_id=room_id, mxid=mxid, resolved_by=source, reason=unclear)
        return _result(False, room_id=room_id, mxid=mxid, resolved_by=source,
                       reason=degrade_reason_from(e, write=True))
    except (URLError, TimeoutError) as e:
        return _result(False, room_id=room_id, mxid=mxid, resolved_by=source,
                       reason=f"network error: {e}")
    # Same envelope as `say`, so the same reading — see receipt.py.
    _state, event_id, _reason = _receipt.classify(parsed)
    return _result(True, room_id=room_id, mxid=mxid, event_id=event_id, resolved_by=source, posted=True)
