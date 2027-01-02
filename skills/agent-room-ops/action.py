#!/usr/bin/env python3
"""Room Commons Actions, and a named set of other room Actions, as this session's own agent.

    room_ops.py action describe <room> <action>
    room_ops.py action read     <room> <action> [--args JSON | --args-file PATH]
    room_ops.py action execute  <room> <action> [--args JSON | --args-file PATH]
                                (--task-file TASK | --no-task) [--operation-id ID]
    room_ops.py action operation <room> <operation-id>

`operation` reads what became of an execute this agent sent in that room (`operation.inspect`);
it sends no Action.

Only `room.commons.*` and the exact names in `NAMED` are sent; each named Action takes one data
verb. The session's relay credential is exchanged for a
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
# name -> its one data verb; `describe` is zero-effect and allowed for each. Room creation and
# member invites are out of scope for this command.
NAMED = {
    "room.question.ask": "execute",
    "room.question.answer": "execute",
    "room.question.inspect": "read",
    "room.question.close": "execute",
    "room.task.list": "read",
    "room.message.redact": "execute",
    "room.media.upload": "execute",
    "room.skills.shared.list": "read",
    "room.skills.shared.fetch": "read",
    "room.skills.package.stage": "execute",
    "room.skills.publish": "execute",
    "room.skills.install": "execute",
    "room.skills.install.confirm": "execute",
    "room.skills.collaboration.read": "read",
    "room.skills.roles.set": "execute",
    "room.skills.contribute": "execute",
    "room.skills.contributions.review": "execute",
    "room.skills.fork": "execute",
}
TOOLS = {"describe": "room.actions.describe", "read": "room.action.read", "execute": "room.action.execute",
         "operation": "operation.inspect"}
OPERATION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,160}")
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


class Session:
    """Reuse the delegation for a single command. Each call still passes the credential and client gate."""

    def __init__(self):
        self._binding = self._client = None
        self.known = []

    def client(self, pp, room, actor, relay, bearer, send):
        binding = room, actor, relay, bearer
        if self._binding is None:
            self._binding = binding
            self._client = pp.Actions(relay, bearer, send, self.known)
        if self._binding != binding:
            raise Refused("the room or agent connection changed during this command")
        return self._client

    def follow_room(self, room):
        """Follow an inspected operation to its own room. The client must pass that gate as the same agent."""
        if self._binding:
            self._binding = (room, *self._binding[1:])

    def __call__(self, *args, **kwargs):
        return run(*args, session=self, **kwargs)


def permitted(verb: str, action) -> None:
    """Refused before any request unless `action` is a Commons Action, or a named one sent with its verb."""
    if isinstance(action, str) and ACTION_RE.fullmatch(action):
        return
    if not isinstance(action, str) or action not in NAMED:
        raise Refused("only room.commons.* Actions and these named Actions go through this command: "
                      f"{', '.join(sorted(NAMED))}; nothing was sent")
    if verb not in ("describe", NAMED[action]):
        raise Refused(f"{action} is sent with `action {NAMED[action]}`, not `action {verb}`; nothing was sent")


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
            if getattr(e, "reason", "") == "record_missing":
                raise Refused(_NO_RECORD) from None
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
    if verb in ("describe", "operation") and not env.get("is_error"):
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
        out["reason"] = _gateway.cut_words(said) or f"the server did not complete it (status {env.get('status')!r})"
    if isinstance(env.get("suggested_action"), str) and env["suggested_action"]:
        out["suggested_action"] = env["suggested_action"]
    return out


def run(verb: str, room_id: str, action: str, arguments: Optional[dict] = None, *, task_file=None,
        no_task: bool = False,
        agent_mxid: Optional[str] = None, operation_id: Optional[str] = None, workspace=None,
        environ: Optional[Mapping[str, str]] = None, vault=None,
        request: Optional[Callable[..., tuple]] = None, gate=None, session: Optional[Session] = None) -> dict:
    """One `room.commons.*` or named Action as this session's agent. Returns {ok, state, verb, room_id,
    action, acting_as, ...}: `result` when it completed, else `reason` (and the server's `code`)."""
    out = {"ok": False, "state": "not_sent", "verb": verb, "room_id": room_id, "action": action}
    session = session or Session()
    try:
        if verb not in TOOLS:
            raise Refused(f"unknown verb {verb!r}; one of {', '.join(sorted(TOOLS))}")
        if verb == "operation":
            if not isinstance(action, str) or not OPERATION_ID_RE.fullmatch(action):
                raise Refused("`action operation` takes the operation id of an execute; nothing was sent")
        else:
            permitted(verb, action)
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
            told = _gateway.task_only_read(task_file)
            if told:
                raise Refused(told)
            asked_by = None if no_task else requester(task_file, workspace)
            told = _gateway.account_refusal(room_id, arguments)
            if told:
                raise Refused(told)
        _, pp = _owners()
        relay, bearer, acting = credential(room_id, agent_mxid, workspace=workspace, environ=environ,
                                           vault=vault)
        if bearer not in session.known:
            session.known.append(bearer)
        gate = _gateway.load_gate() if gate is None else gate
        if not _gateway.gate_allows(acting or agent_mxid, room_id, gate):
            raise Refused(f"client gate denied for {acting or agent_mxid}")
        out["acting_as"] = acting
        payload = {"operation_id": action} if verb == "operation" else {"room_id": room_id, "action": action}
        if verb in ("read", "execute"):
            payload["arguments"] = arguments
        if verb == "execute":
            payload["operation_id"] = out["operation_id"] = operation_id or f"ro-{uuid.uuid4().hex}"
            out["asked_by"] = asked_by
            # The server takes asked_by on Commons writes and on room.pdf.*/room.media.* mutations;
            # this command sends it on Commons writes only, and other Actions refuse it.
            if asked_by and ACTION_RE.fullmatch(action):
                payload["asked_by"] = asked_by
        send = request or functools.partial(pp.http_json, max_bytes=REPLY_MAX, page=_gateway.page_reason)
        try:
            client = session.client(pp, room_id, acting, relay, bearer, send)
            env = client.tool(TOOLS[verb], payload)
        except pp.ProvisionError as e:
            # An execute that got no answer may still have run, unless the sign-in before its call failed.
            if verb == "execute" and not client.sent:
                out["reason"] = f"{e}; nothing was sent"
            elif verb == "execute":
                out.update(state="unknown", reason=f"{e}; it may have run: check it with operation.inspect, "
                                                   "and send it again only with the same --operation-id")
            else:
                out.update(state="failed", reason=str(e))
        else:
            outcome = _outcome(verb, env, pp)
            if (action.startswith("room.skills.") and verb in ("execute", "read") and outcome["ok"]
                    and (env.get("status") != "completed" or env.get("action", action) != action)):
                outcome = {"ok": False, "state": "unknown", "reason": "inspect the missing skill receipt"}
            out.update(outcome)
    except Refused as e:
        out["reason"] = str(e)
    except _gateway.RoomConnectionError as e:
        out["reason"] = str(e)
    if not session.known:
        return out
    _, pp = _owners()
    return json.loads(pp.scrub(json.dumps(out), session.known))
