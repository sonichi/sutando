#!/usr/bin/env python3
"""Whose task this is, and whether it is still open: the one rule every answerer asks.

Two failures share a cause: a session answering a task that is not its own (bug report
fb_1ab44366dd). The core read the shared tasks/ folder by hand, found a task a router had
handed to a pool worker, decided it was "for someone else" and published `[no-send]` under
that task's id. The task closed; the worker's real reply a minute later was published into
a closed task and went nowhere, with exit 0.

`foreign_seat` answers "is this task another seat's?":
  - a worker-pool sentinel (deliveries/<worker>/<task>…, `pool_holder`) names a holder that
    is not this session's worker; or
  - the task's `receiving_instance` is the agent of a pool worker's own connection row
    (state/connections.json) and that worker is not this session's. The header counts only when
    the task's envelope verifies (`task_envelope.verify_text`) and is read by
    `attested_task_headers`: an unsigned or altered task, or a line below `task:`, refuses nothing.
This session's worker is `SUTANDO_WORKER_ID` (`connections.SESSION_WORKER_ENV`), else
`SUTANDO_INSTANCE_ID`; neither set is the core. Anything unreadable fails OPEN (None): a guard
that cannot read the pool must not stop the core answering its own queue.

`closed_reason` answers "was this task already answered and closed?": its task file was
archived out of its tasks folder, and a ready result for it exists, live or archived
(`task_dispatch.has_ready_result`). A wake turn writes a new live task file, so it stays open.

    python3 src/seat_guard.py foreign <workspace> <task-id>   # exit 0 foreign (prints why), 1 not
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping, Optional

_SRC = Path(__file__).resolve().parent
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def session_seat(environ: Optional[Mapping[str, str]] = None) -> str:
    """This session's pool worker id, or "" for the core."""
    environ = os.environ if environ is None else environ
    return str(environ.get("SUTANDO_WORKER_ID") or environ.get("SUTANDO_INSTANCE_ID") or "").strip()


def _task_file(tasks_dir: Path, task_id: str) -> Optional[Path]:
    """The task's live file in `tasks_dir`, else its archived one; None when neither is found."""
    try:
        import task_archive
        live = task_archive.find_task_file(tasks_dir, task_id)
        if live is not None:
            return Path(live)
        import local_task_protocol
        archived = local_task_protocol.find_archived_task(tasks_dir, task_id)
        return Path(archived) if archived is not None else None
    except Exception:  # noqa: BLE001 — fail open
        return None


def _receiving_instance(task_file: Optional[Path], workspace: Path) -> str:
    """The agent the task is addressed to, read only from a task whose envelope verifies; else ""."""
    if task_file is None:
        return ""
    try:
        from task_envelope import attested_task_headers, verify_text
        text = task_file.read_text(encoding="utf-8", errors="replace")
        # A header is anyone's text until its writer's stamp verifies; unverified, it refuses nothing.
        if verify_text(text, workspace).get("verdict") != "verified":
            return ""
        return str(attested_task_headers(text, workspace).headers.get("receiving_instance") or "").strip()
    except Exception:  # noqa: BLE001 — fail open
        return ""


def _worker_agents(workspace: Path) -> dict:
    """{agent mxid: worker id} for every pool worker's own connection row; {} when unreadable."""
    try:
        import connections
        record = connections._record_or_none(workspace)
    except Exception:  # noqa: BLE001 — fail open
        return {}
    agents = {}
    for row in (record or {}).get("rows", []) if isinstance(record, dict) else []:
        worker = str(row.get("worker") or "")
        agent = str(row.get("agent_mxid") or "").strip()
        if worker and agent:
            agents[agent] = worker
    return agents


def foreign_seat(workspace, task_id: str, environ: Optional[Mapping[str, str]] = None,
                 tasks_dir=None) -> Optional[str]:
    """Why `task_id` is another seat's to answer, or None when it is this session's (or unknown).

    A falsy `workspace` is the resolved one."""
    try:
        from workspace_default import resolve_workspace
        ws = Path(workspace) if workspace else Path(resolve_workspace(migrate=False))
    except Exception:  # noqa: BLE001 — fail open: no workspace, no refusal
        return None
    me = session_seat(environ)
    try:
        from pool_holder import pool_holder
        holder = pool_holder(ws, task_id)
    except Exception:  # noqa: BLE001 — fail open: an unreadable pool is not a refusal
        holder = None
    if holder and holder != me:
        return f"{task_id} was handed to pool worker {holder}; only that worker answers it"
    said = _receiving_instance(_task_file(Path(tasks_dir) if tasks_dir else ws / "tasks", task_id), ws)
    worker = _worker_agents(ws).get(said) if said else None
    if worker and worker != me:
        return f"{task_id} is addressed to {said}, pool worker {worker}'s agent; only that worker answers it"
    return None


def closed_reason(results_dir, tasks_dir, task_id: str) -> Optional[str]:
    """Why `task_id` is already closed (answered, its task file archived), or None while it is open."""
    try:
        import local_task_protocol
        import task_archive
        if task_archive.find_task_file(Path(tasks_dir), task_id) is not None:
            return None
        # Closed means archived: a task with no file anywhere is unknown here, not closed.
        if local_task_protocol.find_archived_task(Path(tasks_dir), task_id, include_live=False) is None:
            return None
        from delivery.task_dispatch import has_ready_result
        if has_ready_result(results_dir, f"{task_id}.txt"):
            return (f"{task_id} is already closed: an earlier result answered it and its task is "
                    "archived, so nothing would deliver this body")
    except Exception:  # noqa: BLE001 — fail open
        return None
    return None


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 3 or argv[0] != "foreign":
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    why = foreign_seat(argv[1], argv[2])
    if why:
        print(why)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
