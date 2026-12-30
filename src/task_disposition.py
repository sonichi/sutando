#!/usr/bin/env python3
"""What happened to a task whose file is not where a notification said it was.

A task named by a watcher notification can be gone by the time it is read: a lane
claimed it, a bridge archived it after delivery, or it was answered. None of those
is missing state, so a reader resolves the id here before treating it as an error.

    python3 src/task_disposition.py <task-id> [--workspace DIR] [--held]

Prints one word: pending | claimed | answered | archived | missing (exit 0), or
exits 2 on an id that cannot be looked up. With --held an open task is `held` while a background agent of the
calling session may still work on it (task_delegation.agent_may_be_at_work), so it is not handed over a second time. Only `missing` is unexplained, and even
that is the owner's to read in a log or the owner's DM, never a task conversation.
"""
from __future__ import annotations

import argparse
import calendar
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import holder_lock  # noqa: E402
import task_delegation  # noqa: E402
import task_lookup  # noqa: E402
from connections import task_home  # noqa: E402
from delivery.task_dispatch import find_ready_result, ready_result_filenames
from local_task_protocol import find_archived_task, valid_archive_lookup_id  # noqa: E402
from task_archive import find_task_file  # noqa: E402

PENDING, CLAIMED, ANSWERED, ARCHIVED, MISSING = "pending", "claimed", "answered", "archived", "missing"
HELD = "held"
SETTLED = frozenset((ANSWERED, ARCHIVED))
# A worker's delivery sentinel for a task in one of these owes no work.
SPENT = frozenset((ANSWERED, ARCHIVED, MISSING))


def task_disposition(workspace, task_id: str, *, unanswered: bool = False) -> str:
    """The task's state, answered first: a ready result anywhere settles it whatever the task file says.
    `unanswered=True` is a caller that already looked for a result in bulk; the lookup is skipped."""
    if not valid_archive_lookup_id(task_id):
        raise ValueError("not a task id")
    home = task_home(task_id, Path(workspace))
    answered = not unanswered and (find_ready_result(home["results"], task_id) is not None
                                   or task_lookup.find_other_archived_ready_result(workspace, task_id) is not None)
    return _decide(workspace, home["tasks"], task_id, answered)


def task_dispositions(workspace, task_ids) -> dict:
    """`task_disposition` for many ids, results looked up in one bulk pass; invalid ids are left out."""
    root = Path(workspace)
    homes: dict = {}
    for t in sorted({t for t in task_ids if valid_archive_lookup_id(t)}):
        home = task_home(t, root)
        homes.setdefault((home["tasks"], home["results"]), []).append(t)
    out = {}
    for (tasks, results), ids in homes.items():
        ready = ready_result_filenames(results, [f"{t}.txt" for t in ids])
        out.update({t: _decide(root, tasks, t, f"{t}.txt" in ready
                               or task_lookup.find_other_archived_ready_result(root, t) is not None) for t in ids})
    return dict(sorted(out.items()))


def _decide(workspace, tasks: Path, task_id: str, answered: bool) -> str:
    if answered:
        return ANSWERED
    live = find_task_file(tasks, task_id)
    if live is not None:
        return PENDING if live.name == f"{task_id}.txt" else CLAIMED
    if find_archived_task(tasks, task_id) is not None or task_lookup.find_other_archived_task(workspace, task_id):
        return ARCHIVED
    return MISSING


def held(workspace, task_id: str, session_pid: int) -> bool:
    """Whether a background agent of the session whose process is `session_pid` may be at work on this open task."""
    home = task_home(task_id, Path(workspace))
    began = holder_lock.start_time(session_pid)
    since = calendar.timegm(time.strptime(began, "%Y-%m-%dT%H:%M:%SZ")) if began else None
    return task_delegation.agent_may_be_at_work(workspace, task_id, task_file=home["tasks"] / f"{task_id}.txt", since=since)


def _task_id(arg: str) -> str:
    name = Path(arg).name
    return name[:-4] if name.endswith(".txt") else name


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("task", help="task id or task file name")
    ap.add_argument("--workspace", help="workspace root (default: resolved workspace)")
    ap.add_argument("--held", action="store_true", help="say `held` for an open task a background agent of the calling session works on")
    args = ap.parse_args(argv)
    if args.workspace:
        workspace = Path(args.workspace)
    else:
        from workspace_default import resolve_workspace
        workspace = resolve_workspace(migrate=False)
    try:
        word = task_disposition(workspace, _task_id(args.task))
        print(HELD if word == PENDING and args.held and held(workspace, _task_id(args.task), os.getppid()) else word)
    except ValueError as e:
        print(f"task_disposition: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
