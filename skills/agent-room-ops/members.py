#!/usr/bin/env python3
# DEPRECATION NOTICE: room ops is being replaced by the AG2 Space MCP; use its room Actions.
# Kept only as the fallback when the MCP is unreachable (see SKILL.md).
"""room-ops · members — enumerate a room's members (op `members`).

Closes the client half of a gap the gateway never had: `POST /v1/room`
{"op": "members"} has always returned every member with a display name, and
nothing exposed it. Until now an agent could see who had SPOKEN (by reading
history) but not who was PRESENT, so a member who had never posted was
invisible — which is how two peer agents in a 20-member room stayed unfindable
while `resolve` returned "no agent matches" for them.

`kind` is DERIVED here, not reported by the gateway: the member record carries
only `user_id` and `display_name`. See `classify_member` for what it can and
cannot tell you.
"""
from __future__ import annotations

from _gateway import gateway, http_json, degrade_reason_from, server_words, HTTPError, URLError

# `.agent:` is the platform's registration suffix; the prefixes are the legacy conventions
# and MIRROR cinny `src/app/utils/agentMxid.ts:14-22` — change both lists together.
_AGENT_SUFFIX = ".agent:"
_AGENT_PREFIXES = ("sutando-", "codex-", "hermes-", "openclaw-", "cline-", "pi-", "kilo-")


def classify_member(user_id: str) -> str:
    """"agent" | "human" — a NAMING heuristic, not an authoritative claim.

    The gateway returns no account-type field, so this reads the mxid. It is
    right for every member of every room observed so far and it will be wrong
    for any agent registered outside both conventions; treat a "human" verdict
    as "no agent marker found", which is the weaker statement it actually
    supports. Callers that must not be wrong should ask the platform, not this.
    """
    uid = (user_id or "").strip()
    if _AGENT_SUFFIX in uid:
        return "agent"
    # Anchored at the start of the LOCALPART: a human named for a product
    # ("@notsutando-x") must not be reclassified.
    if uid.lstrip("@").split(":", 1)[0].startswith(_AGENT_PREFIXES):
        return "agent"
    return "human"


def _result(ok, *, members=None, reason=None, unidentified=0):
    # `unidentified` counts gateway rows dropped for lacking a user_id, so a caller that
    # must account for every member can tell a short list from a complete one.
    return {"ok": bool(ok), "members": members or [], "reason": reason,
            "unidentified": unidentified}


def room_members(room_id: str, agent_mxid=None):
    """→ {ok, members, reason, unidentified}; each member is {user_id, display_name, kind}."""
    base, headers = gateway(room_id)
    if not base:
        return _result(False, reason="no gateway configured")
    try:
        _status, res = http_json("POST", f"{base}/v1/room", headers,
                                 {"op": "members", "room_id": room_id})
    except HTTPError as e:
        return _result(False, reason=degrade_reason_from(e))
    except (URLError, TimeoutError) as e:
        return _result(False, reason=f"network error: {e}")
    if not isinstance(res, dict):
        return _result(False, reason="malformed gateway response")
    if res.get("error"):
        return _result(False, reason=server_words(res))
    if res.get("ok") is False:
        return _result(False, reason=str(res.get("reason") or "gateway declined"))
    out, unidentified = [], 0
    for m in res.get("members") or []:
        uid = str(m.get("user_id") or "") if isinstance(m, dict) else ""
        if not uid:
            unidentified += 1
            continue
        out.append({"user_id": uid,
                    "display_name": str(m.get("display_name") or ""),
                    "kind": classify_member(uid)})
    return _result(True, members=out, unidentified=unidentified)
