#!/usr/bin/env python3
"""Room Commons Actions, and a named set of other room Actions, as this session's own agent.

    room_ops.py action describe <room> <action>
    room_ops.py action read     <room> <action> [--args JSON | --args-file PATH]
    room_ops.py action execute  <room> <action> [--args JSON | --args-file PATH]
                                (--task-file TASK | --no-task) [--operation-id ID]

Only `room.commons.*` and the exact names in `NAMED` are sent; each named Action takes one data verb,
and the two that create rooms or add members stay off until the skill's manifest config turns them
on. The session's relay credential is exchanged for a
short-lived delegation and the Action runs on the server's MCP endpoint
(`pool_provision.Actions`, the one client for that exchange); both tokens stay in this process's
memory and are scrubbed from everything returned.

Whose agent: the one a post from this session in that room goes out as
(`connections.connection_for_room`, as `say` resolves it). A pool worker's session is refused
when that is not the worker's own agent; it never falls back to the core's.

For whom: an `execute` names its task with `--task-file`; the person who asked is read from the
task's own headers and sent as `asked_by`, so the server holds the write to that person's rights
as well as the agent's. A task that names no sender is refused. Work nobody asked for says so
with `--no-task` and carries no `asked_by`; an execute with neither is refused.
"""
from __future__ import annotations

import functools
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Callable, Mapping, Optional, Tuple

import _gateway

ACTION_RE = re.compile(r"room\.commons\.[a-z0-9_]+(?:\.[a-z0-9_]+)*")
MANIFEST = Path(__file__).resolve().parent / "manifest.json"
# name -> (its data verb, the manifest config key that must be on or None, target kind). `describe`
# is zero-effect and allowed for each; a room-targeted call still resolves its agent from <room>.
NAMED = {
    "room.question.ask": ("execute", None, "room"),
    "room.question.inspect": ("read", None, "room"),
    "room.message.redact": ("execute", None, "room"),
    "room.member.invite": ("execute", "ROOM_OPS_ALLOW_MEMBER_INVITE", "room"),
    "room.create": ("execute", "ROOM_OPS_ALLOW_ROOM_CREATE", "account"),
}
TOOLS = {"describe": "room.actions.describe", "read": "room.action.read", "execute": "room.action.execute"}
# The server's own rule for `asked_by`.
ASKED_BY_RE = re.compile(r"@[^\s:]+:[^\s]+")
ASKED_BY_MAX = 255
REPLY_MAX = 8 * 1024 * 1024


_NOT_OWN = ("a post from this worker's session in this room goes out as the core's agent, and a Commons "
            "Action is never sent as the core's agent; hand the write to the core, or give this worker "
            "its own agent on the room's server")
_NO_RECORD = ("this checkout's workspace records no connection of this worker's own, so its agent is "
              "unknown; run the command from the install's own checkout, whose workspace holds the "
              "connections record")


class Refused(Exception):
    """Nothing was sent; the text says why and what to do instead. It never carries a secret."""


def permitted(verb: str, action, environ: Optional[Mapping[str, str]] = None) -> str:
    """The Action's target kind ("room" or "account") when this command may send it with `verb`;
    Refused before any request otherwise, naming the way through."""
    if isinstance(action, str) and ACTION_RE.fullmatch(action):
        return "room"
    if not isinstance(action, str) or action not in NAMED:
        raise Refused("only room.commons.* Actions and these named Actions go through this command: "
                      f"{', '.join(sorted(NAMED))}; nothing was sent")
    data_verb, key, target = NAMED[action]
    if verb == "describe":
        return target
    if verb != data_verb:
        raise Refused(f"{action} is sent with `action {data_verb}`, not `action {verb}`; nothing was sent")
    if key:
        _owners()
        from skill_config import enabled
        if not enabled(key, MANIFEST, environ):
            raise Refused(f"{action} is off on this install; the owner turns it on by setting {key} to true "
                          "(this skill's manifest.json config, or the host's .env); nothing was sent")
    return target


def _owners():
    """(connections, pool_provision): who the session acts as, and the Actions client."""
    here = Path(os.path.realpath(__file__)).parent
    for path in (here.parents[1] / "src", here.parent / "worker-pool" / "scripts"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    try:
        import connections
        import pool_provision
    except ImportError as e:
        raise Refused(f"Actions need this checkout's connections record and worker-pool skill ({e.name} "
                      "is not importable); use the hosted MCP room tools instead") from None
    return connections, pool_provision


def requester(task_file, workspace=None) -> Optional[str]:
    """The person a task was asked by, from the headers its writer put above the body: the relay's
    `asked_by`, else `user_id`. Refused for a task that cannot be read or names no room user."""
    try:
        text = Path(task_file).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        raise Refused(f"the task file cannot be read ({type(e).__name__}), so who asked is unknown; "
                      "nothing was sent") from None
    _owners()
    from task_envelope import attested_task_headers
    headers = attested_task_headers(text, workspace).headers
    who = str(headers.get("asked_by") or headers.get("user_id") or "").strip()
    if not who or len(who) > ASKED_BY_MAX or not ASKED_BY_RE.fullmatch(who):
        raise Refused("the task file names no sender that is a room user id (@name:server), so the write "
                      "cannot be held to that person's rights; nothing was sent")
    return who


def credential(room_id: str, agent_mxid: Optional[str] = None, *, workspace=None,
               environ: Optional[Mapping[str, str]] = None, vault=None) -> Tuple[str, str, Optional[str]]:
    """(relay URL, bearer, acting agent) for an Action in `room_id`, resolved as a post there is. A
    worker's session gets its own agent's or Refused; None only for a core install that records none."""
    connections, _ = _owners()
    worker = connections.session_worker(environ)
    named = str((os.environ if environ is None else environ).get(connections.SESSION_WORKER_ENV) or "")
    if named and not worker:
        raise Refused(f"{connections.SESSION_WORKER_ENV} is set but is not a pool worker id, so whose "
                      "agent this session acts as is unknown; nothing was sent")
    if worker:
        try:
            row = connections.connection_for_room(room_id, workspace, environ)
            acting = connections.room_agent_mxid(room_id, workspace=workspace, environ=environ)
            if row is None or row.get("worker") != worker or not acting:
                raise Refused(_NOT_OWN if row is not None else _NO_RECORD)
            gateway_url, token = connections.connection_credential(row, environ, vault=vault)
        except connections.ConnectionsError as e:
            raise Refused(f"this worker's own credential is not usable ({e}); nothing was sent") from None
        if agent_mxid and agent_mxid != acting:
            raise Refused(f"--agent names {agent_mxid}, but this worker acts as {acting}; nothing was sent")
        relay = (connections.gateway_url_of(token) or gateway_url).rstrip("/")
        return relay, connections.secret_of(token) or token.strip(), acting
    base, headers = _gateway.gateway(room_id)
    scheme, _, bearer = str(headers.get("Authorization") or "").partition(" ")
    if not base or scheme != "Bearer" or not bearer:
        raise Refused("no gateway credential is configured for this room; nothing was sent")
    try:
        acting = connections.room_agent_mxid(room_id, workspace=workspace, environ=environ)
    except connections.ConnectionsError as e:
        raise Refused(str(e)) from None
    return base, bearer, acting or None


def _outcome(verb: str, env: Mapping[str, object], pp) -> dict:
    """The server's answer as {ok, state, ...}: only a completed call is ok."""
    if verb == "describe" and not env.get("is_error"):
        return {"ok": True, "state": "done", "result": dict(env)}
    state = pp.approval_state(env)
    if state == "done" and (verb != "read" or isinstance(env.get("result"), dict)):
        result = env.get("result")
        return {"ok": True, "state": "done", "result": result if isinstance(result, dict) else dict(env)}
    out = {"ok": False, "state": "refused" if state == "done" else state}
    code = pp.error_code(env) or (env.get("code") if isinstance(env.get("code"), str) else "")
    if code:
        out["code"] = code
    said = env.get("message") if isinstance(env.get("message"), str) else ""
    if state == "held":
        out["reason"] = ("waiting for its approval; do NOT run it again (it runs once approved): "
                         "check it with operation.inspect")
    else:
        out["reason"] = said or f"the server did not complete it (status {env.get('status')!r})"
    if isinstance(env.get("suggested_action"), str) and env["suggested_action"]:
        out["suggested_action"] = env["suggested_action"]
    return out


def run(verb: str, room_id: str, action: str, arguments: Optional[dict] = None, *, task_file=None,
        no_task: bool = False,
        agent_mxid: Optional[str] = None, operation_id: Optional[str] = None, workspace=None,
        environ: Optional[Mapping[str, str]] = None, vault=None,
        request: Optional[Callable[..., tuple]] = None, gate=None) -> dict:
    """One `room.commons.*` or named Action as this session's agent. Returns {ok, state, verb, room_id,
    action, acting_as, ...}: `result` when it completed, else `reason` (and the server's `code`)."""
    out = {"ok": False, "state": "not_sent", "verb": verb, "room_id": room_id, "action": action}
    known: list = []
    try:
        if verb not in TOOLS:
            raise Refused(f"unknown verb {verb!r}; one of {', '.join(sorted(TOOLS))}")
        target = permitted(verb, action, environ)
        if not room_id:
            raise Refused("room_id required")
        arguments = {} if arguments is None else arguments
        if not isinstance(arguments, dict):
            raise Refused("the Action's arguments must be a JSON object")
        asked_by = None
        if verb == "execute":
            if (task_file is None) != bool(no_task):
                raise Refused("an execute names who it is for: --task-file <the task it answers>, or "
                              "--no-task for work nobody asked for (never both); nothing was sent")
            asked_by = None if no_task else requester(task_file, workspace)
        _, pp = _owners()
        relay, bearer, acting = credential(room_id, agent_mxid, workspace=workspace, environ=environ,
                                           vault=vault)
        known.append(bearer)
        gate = _gateway.load_gate() if gate is None else gate
        if not _gateway.gate_allows(acting or agent_mxid, room_id, gate):
            raise Refused(f"client gate denied for {acting or agent_mxid}")
        out["acting_as"] = acting
        # An account Action names no room; <room> only chose whose agent sends it.
        payload = {"action": action, "target_kind": "account"} if target == "account" else \
            {"room_id": room_id, "action": action}
        if verb != "describe":
            payload["arguments"] = arguments
        if verb == "execute":
            payload["operation_id"] = out["operation_id"] = operation_id or f"ro-{uuid.uuid4().hex}"
            out["asked_by"] = asked_by
            # The server takes asked_by on Commons writes only and refuses it on any other Action.
            if asked_by and ACTION_RE.fullmatch(action):
                payload["asked_by"] = asked_by
        send = request or functools.partial(pp.http_json, max_bytes=REPLY_MAX)
        try:
            env = pp.Actions(relay, bearer, send, known).tool(TOOLS[verb], payload)
        except pp.ProvisionError as e:
            # An execute that got no answer may still have run: its outcome is unknown, not "not sent".
            if verb == "execute":
                out.update(state="unknown", reason=f"{e}; it may have run: check it with operation.inspect, "
                                                   "and send it again only with the same --operation-id")
            else:
                out.update(state="failed", reason=str(e))
        else:
            out.update(_outcome(verb, env, pp))
    except Refused as e:
        out["reason"] = str(e)
    except _gateway.RoomConnectionError as e:
        out["reason"] = str(e)
    if not known:
        return out
    _, pp = _owners()
    return json.loads(pp.scrub(json.dumps(out), known))
