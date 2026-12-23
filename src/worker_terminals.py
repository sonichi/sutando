"""The terminals of the pool's workers: what each worker is called and the tmux session it runs in.

Read from records the pool keeps in the workspace: `state/roster.json` for who is a worker, its name and the
order, and `state/workers/<id>/incarnations.json` for the session of the run that is open. A worker with an
agent of its own is left out unless the caller asks for those too. No roster means no pool, and so no workers. A record that is there but cannot be read is not an empty one: the caller hands back
what it was last told, and that stands. Whether a session still runs is the caller's to ask tmux.
The caller passes the workspace; nothing here is written.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping, NamedTuple, Optional, Sequence

import roster_membership
from bounded_file_read import read_regular


class WorkerTerminal(NamedTuple):
    worker_id: str
    name: str  # "" when nobody named it
    socket: str
    session: str


class Reading(NamedTuple):
    terminals: "list[WorkerTerminal]"  # in the roster's order
    problem: str = ""                  # what could not be read
    own_agent: "tuple[str, ...]" = ()  # sessions left out because the worker has an agent of its own


class Unreadable(Exception):
    """A record exists and does not say what it should."""


def _load(path: Path, key: str, kind: type):
    """`key` of the JSON record at `path`; None when there is no such file."""
    text, reason = read_regular(str(path))
    if text is None:
        if reason:
            raise Unreadable(path.name)
        return None
    try:
        value = json.loads(text)[key]
    except (ValueError, LookupError, TypeError, RecursionError):
        raise Unreadable(path.name) from None
    if not isinstance(value, kind):
        raise Unreadable(path.name)
    return value


def open_run(runs: Sequence) -> Optional[dict]:
    """The run that has not ended. The newest wins, because a crash can leave an older one unclosed."""
    return next((r for r in reversed(runs) if isinstance(r, dict) and r.get("ended_at") is None), None)


def _has_own_agent(workspace: Path, worker_id: str) -> bool:
    """Whether it holds an agent identity of its own, serving or not."""
    import connections
    try:
        who = connections.worker_identity_decision(worker_id, workspace=workspace, environ={}, allow_core=True)
    except connections.ConnectionsError as e:
        if getattr(e, "reason", "") in ("record_missing", "record_unreadable"):
            raise Unreadable(connections.STATE_NAME) from None
        return True
    return who.get("acts_as") != "core"


def _terminal(workspace: Path, worker_id: str, name: str, row: Mapping) -> Optional[WorkerTerminal]:
    state = workspace / "state"
    run = open_run(_load(state / "workers" / worker_id / "incarnations.json", "incarnations", list) or [])
    tmux = (run or {}).get("tmux")
    socket, session = (tmux.get("socket"), tmux.get("session_name")) if isinstance(tmux, dict) else (None, None)
    if not (isinstance(socket, str) and socket and isinstance(session, str) and session):
        return None
    # A Codex app-server seat's pane is its log, not a terminal; keys there reach the seat program itself.
    if "codex" in (row.get("runtime"), run.get("runtime")) and (state / "codex-seat" / session / "host.json").is_file():
        return None
    return WorkerTerminal(worker_id, name, socket, session)


def read(workspace, before: Sequence[WorkerTerminal] = (), *, own_agents: bool = False) -> Reading:
    """What the records say now. `before` is the last answer's terminals."""
    workspace = Path(workspace)
    try:
        rows = _load(workspace / "state" / "roster.json", "workers", dict) or {}
    except Unreadable as e:
        return Reading(list(before), f"{e} cannot be read")
    last, found, problem, left_out = {w.worker_id: w for w in before}, [], "", []
    for worker_id, row in rows.items():
        if not roster_membership.is_member(row):
            continue
        row = row if isinstance(row, Mapping) else {}
        label = row.get("display_label") or row.get("label")
        name = label if isinstance(label, str) and label != worker_id else ""
        try:
            one = _terminal(workspace, worker_id, name, row)
            if one is not None and not own_agents and _has_own_agent(workspace, worker_id):
                left_out.append(one.session)
                continue
        except Unreadable as e:
            problem = f"{e} cannot be read"
            one = last[worker_id]._replace(name=name) if worker_id in last else None
        if one is not None:
            found.append(one)
    return Reading(found, problem, tuple(left_out))
