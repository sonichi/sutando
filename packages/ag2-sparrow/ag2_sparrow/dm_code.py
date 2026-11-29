"""A sign-in code the owner pastes as a plain message in their DM with the agent (owner 11-28).

The account card's sealed code box stays; this is the other way in. When the card starts a sign-in in a
room whose members are exactly the agent and the owner, it `arm`s a wait file in the bridge's state dir
naming that room, the owner, the agent and the sign-in. The bridge then `intercept`s the owner's next
single-line message there that has the shape of the sign-in page's code, while that very sign-in still
waits: the code goes to the one-time store (`card_input`) and the message's body becomes PASTED with
its reference, before anything is written, so the code is in no task file, log, owner-activity record
or saved serve. The card takes it once (`take`). The wait ends at the first such message (a redelivery
of that one is replaced alike) or with the sign-in; anything else stays an ordinary message.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import card_input, detached_login

WAIT_FILE = "sign-in-dm-wait.json"
CARD_ID = "account-sign-in-dm"      # the card_input binding: (CARD_ID, the sign-in's nonce)
INPUT = "code"
# Claude Code's sign-in page shows "<code>#<state>": account.CODE_RE's characters, in that one shape.
CODE_WORDS = re.compile(r"[A-Za-z0-9_\-.~+/=]{8,1024}#[A-Za-z0-9_\-.~+/=]{8,1024}")
CODE_MAX = 2048                     # account.CODE_RE's bound
PASTED = "[sign-in code received %s]"
PASTED_RE = re.compile(r"\[sign-in code received ([0-9a-f]{32})\]")


def looks_like_code(text) -> bool:
    """Whether a message is one line holding only a sign-in code."""
    if not isinstance(text, str) or "\n" in text or "\r" in text:
        return False
    s = text.strip()
    return len(s) <= CODE_MAX and bool(CODE_WORDS.fullmatch(s))


def members(field) -> "set | None":
    """The mxids a `room_members` field lists, None when absent or capped ("(+N more)")."""
    if isinstance(field, list):
        items = [str(m) for m in field]
    elif isinstance(field, str) and field.strip() and "more)" not in field:
        items = field.split(",")
    else:
        return None
    return {m.strip() for m in items if m.strip()}


def owner_dm(fields, agent: str, tier: str, collaborator) -> bool:
    """Whether a message is the owner's, in a room whose members are exactly `agent` and that owner, by
    the attested tier and the broker's roster. Anything unknown is no."""
    sender, agent = str(fields.get("user_id") or "").strip(), str(agent or "").strip()
    if tier != "owner" or collaborator or not sender or not agent or sender == agent:
        return False
    if str(fields.get("channel_kind") or "").strip() != "dm":
        return False
    return members(fields.get("room_members")) == {sender, agent} \
        and str(fields.get("room_member_count") or "").strip() == "2"


def _path(state_dir) -> Path:
    return Path(state_dir) / WAIT_FILE


def _write(state_dir, data: dict) -> None:
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    tmp = _path(state_dir).with_name(WAIT_FILE + ".%d.tmp" % os.getpid())
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(str(tmp), str(_path(state_dir)))


def arm(state_dir, room: str, owner: str, agent: str, sign_in_dir, nonce: str) -> None:
    """Wait for the owner's code in `room` for the sign-in at `sign_in_dir` with this `nonce`."""
    _write(state_dir, {"room": room, "owner": owner, "agent": agent, "dir": str(sign_in_dir), "nonce": nonce})


def disarm(state_dir) -> None:
    try:
        _path(state_dir).unlink()
    except OSError:
        pass


def _waiting(wait: dict) -> bool:
    """Whether the sign-in the wait names still waits, as account.waiting reads it, with the same nonce."""
    d = Path(str(wait.get("dir") or ""))
    if not wait.get("dir") or (d / "result.json").exists():
        return False
    try:
        nonce = (d / "card").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    alive = detached_login.ours(detached_login.read_json(d / "pids.json").get("supervisor"))
    return bool(alive) and nonce == wait.get("nonce")


def intercept(state_dir, task: dict, key: str, agent_of, tier_of) -> bool:
    """Take the owner's pasted code out of `task` (its body becomes PASTED) when a wait asks for it here;
    whether it did. `key` is the broker's task id: a redelivery of a taken message is replaced alike.
    `agent_of()` names this agent and `tier_of()` the sender's (attested tier, collaborator), asked if needed."""
    body = task.get("task")
    if not looks_like_code(body):
        return False
    try:
        wait = json.loads(_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(wait, dict):
        return False
    if wait.get("taken"):
        if not key or wait["taken"] != key:
            return False
        task["task"] = PASTED % (wait.get("ref") if card_input.REF_RE.fullmatch(str(wait.get("ref"))) else "0" * 32)
        return True
    agent = agent_of()
    if not agent or wait.get("agent") != agent:
        return False
    if str(task.get("channel_id") or "") != wait.get("room") or str(task.get("user_id") or "") != wait.get("owner"):
        return False
    if task.get("reply_to_event") or task.get("thread_root") \
            or task.get("interaction_type") in ("forward", "forwarded"):
        return False
    tier, collaborator = tier_of()
    if not owner_dm(task, agent, tier, collaborator) or not _waiting(wait):
        return False
    try:
        ref = card_input.put(state_dir, {INPUT: body.strip()}, {"card_id": CARD_ID, "action": wait.get("nonce")})
    except OSError:
        ref = "0" * 32      # not kept: the card says so, and the code is still written nowhere
    try:
        _write(state_dir, {"taken": key, "ref": ref})     # the first such message only
    except OSError:
        disarm(state_dir)
    task["task"] = PASTED % ref
    return True


def take(state_dir, said: str, nonce: str) -> "str | None":
    """The code a PASTED message refers to, taken once for the sign-in `nonce`; None when `said` is not
    one, '' when its code is gone or was kept for another sign-in."""
    m = PASTED_RE.fullmatch(str(said or "").strip())
    if not m:
        return None
    return str(card_input.take(state_dir, m.group(1), {"card_id": CARD_ID, "action": nonce}).get(INPUT) or "")

