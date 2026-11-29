#!/usr/bin/env python3
"""grant — ask to change which access room members have with the owner's agent.

    room_ops.py grant <room> --tier @user:hs=none|guest|team [--revoke @user:hs]
                             (--task-file TASK | --no-task)

Reads the room's member-access policy with the `room.member_access.read` Action, then sends the
change with `room.member_access.set`, carrying the policy's `event_id` so a change made meanwhile
is refused instead of overwritten. Both go through `action.run`, as this session's own agent.

The server holds every agent-initiated change for the room owner's approval and writes it in the
approver's name. A held change is reported as waiting (`state: held`, exit 0): never send it
again and never write the policy another way. A deployment without these Actions is reported as
such; there is no other write path.
"""
from __future__ import annotations

try:
    import action as _action
except ImportError:  # pragma: no cover - path shim when imported by basename
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import action as _action

READ_ACTION, SET_ACTION = "room.member_access.read", "room.member_access.set"
VALID_TIERS = ("none", "guest", "team")
_ABSENT_TEXT = "not available in this context"


def parse_tier_pairs(pairs: "list | None") -> dict:
    """`@user:hs=team` strings -> {user id: tier}. Rejects unknown tiers."""
    out: dict = {}
    for p in pairs or []:
        who, sep, tier = str(p).partition("=")
        who, tier = who.strip(), tier.strip()
        if not sep or not who or tier not in VALID_TIERS:
            raise ValueError(f"--tier expects @user:hs=<{'|'.join(VALID_TIERS)}>, got {p!r}")
        out[who] = tier
    return out


def build_tiers(pairs: "list | None", revoke: "list | None" = None) -> dict:
    """The `tiers` argument of the set Action: a tier per named id, None for an id to remove."""
    tiers = parse_tier_pairs(pairs)
    for who in revoke or []:
        who = str(who).strip()
        if not who:
            raise ValueError("--revoke expects a user id (@user:hs)")
        if who in tiers:
            raise ValueError(f"{who} is named by both --tier and --revoke")
        tiers[who] = None
    if not tiers:
        raise ValueError("name at least one member: --tier @user:hs=<tier> or --revoke @user:hs")
    return tiers


def _absent(res: dict) -> bool:
    """Whether the server answered that it has no such Action (an older deployment)."""
    return res.get("code") == "NOT_FOUND" or _ABSENT_TEXT in str(res.get("reason") or "").lower()


def _ids_to_add(details) -> list:
    """User ids a refusal's details list (the other ids of an identity that must be named too)."""
    found = []
    for value in (details or {}).values() if isinstance(details, dict) else []:
        for item in value if isinstance(value, list) else []:
            if isinstance(item, str) and item.startswith("@") and item not in found:
                found.append(item)
    return found


def _failure(res: dict, step: str, out: dict) -> dict:
    if _absent(res):
        out.update(state="unavailable",
                   reason=f"this deployment does not have the member-access Action yet ({step}); "
                          "nothing was changed, and there is no other way to make this change from here")
        if res.get("reason"):
            out["platform_reason"] = res["reason"]
        return out
    out.update(state=res.get("state") or "failed", reason=res.get("reason") or "the server did not complete it")
    for key in ("code", "details", "suggested_action", "operation_id"):
        if res.get(key):
            out[key] = res[key]
    add = _ids_to_add(res.get("details"))
    if add:
        out["add_ids"] = add
    return out


def set_member_access(room_id: str, tiers: dict, *, task_file=None, no_task: bool = False,
                      agent_mxid: "str | None" = None, operation_id: "str | None" = None,
                      run=None, **kw) -> dict:
    """Read the policy, then ask for `tiers` on top of it. Returns {ok, state, ...}: `done`,
    `held` (ok, waiting for the room owner's approval), `unavailable`, or the server's refusal."""
    run = run or _action.run
    out = {"ok": False, "state": "not_sent", "room_id": room_id, "tiers": tiers}
    if (task_file is None) != bool(no_task):
        out["reason"] = ("name who the change is for: --task-file <the task it answers>, or --no-task "
                         "for a change nobody asked for (never both); nothing was sent")
        return out
    got = run("read", room_id, READ_ACTION, {}, agent_mxid=agent_mxid, **kw)
    if not got.get("ok"):
        return _failure(got, READ_ACTION, out)
    policy = got.get("result") if isinstance(got.get("result"), dict) else {}
    nested = policy.get("policy") if isinstance(policy.get("policy"), dict) else {}
    event_id = policy.get("event_id") or nested.get("event_id") or None
    res = run("execute", room_id, SET_ACTION, {"expected_event_id": event_id, "tiers": tiers},
              task_file=task_file, no_task=no_task, agent_mxid=agent_mxid, operation_id=operation_id, **kw)
    for key in ("acting_as", "asked_by", "operation_id"):
        if res.get(key):
            out[key] = res[key]
    if res.get("ok"):
        out.update(ok=True, state="done", result=res.get("result"))
    elif res.get("state") == "held":
        out.update(ok=True, state="held", applied=False, waiting_for="owner_approval",
                   reason="waiting for the room owner's approval; it applies once approved. "
                          "Do NOT send it again and do not make the change another way")
        if res.get("approval_id"):
            out["approval_id"] = res["approval_id"]
    else:
        _failure(res, SET_ACTION, out)
    return out
