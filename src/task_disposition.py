#!/usr/bin/env python3
"""What happened to a task whose file is not where a notification said it was.

A task named by a watcher notification can be gone by the time it is read: a lane
claimed it, a bridge archived it after delivery, or it was answered. None of those
is missing state, so a reader resolves the id here before treating it as an error.

    python3 src/task_disposition.py <task-id> [--workspace DIR]
    python3 src/task_disposition.py --stdin [--workspace DIR]

Prints one word: pending | claimed | answered | archived | missing (exit 0), or
exits 2 on an id that cannot be looked up. `--stdin` reads one queued task file per line and
prints `<word> <file name>` for each, looked up in one pass; one it cannot look up gets no line.
Only `missing` is unexplained, and even that is the owner's to read in a log or the owner's DM, never a task conversation.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import task_lookup  # noqa: E402
from connections import task_home  # noqa: E402
from delivery.task_dispatch import find_ready_result, is_wake_turn, ready_result_filenames, turn_answered
from local_task_protocol import find_archived_task, valid_archive_lookup_id  # noqa: E402
from task_archive import find_task_file, task_id_for  # noqa: E402

PENDING, CLAIMED, ANSWERED, ARCHIVED, MISSING = "pending", "claimed", "answered", "archived", "missing"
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


def _readable(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


def file_dispositions(workspace, files) -> list:
    """[(file name, word)] for queued task files (paths, or names in `tasks/`), in order: a claimed name
    counts under its task's id, and a woken task is answered only by a result newer than its file.
    A file whose id or contents cannot be read is left out."""
    root = Path(workspace)
    paths = [root / "tasks" / f for f in files]  # an absolute path stays as given
    ids = {p: task_id_for(p, accept=valid_archive_lookup_id) for p in paths if _readable(p)}
    words = task_dispositions(root, [t for t in ids.values() if t])
    out = []
    for p in paths:
        word = words.get(ids.get(p))
        if word == ANSWERED and is_wake_turn(p) and not turn_answered(
                task_home(ids[p], root)["results"], ids[p], p, root):
            word = PENDING
        if word:
            out.append((p.name, word))
    return out


def _decide(workspace, tasks: Path, task_id: str, answered: bool) -> str:
    if answered:
        return ANSWERED
    live = find_task_file(tasks, task_id)
    if live is not None:
        return PENDING if live.name == f"{task_id}.txt" else CLAIMED
    if find_archived_task(tasks, task_id) is not None or task_lookup.find_other_archived_task(workspace, task_id):
        return ARCHIVED
    return MISSING


def _task_id(arg: str) -> str:
    name = Path(arg).name
    return name[:-4] if name.endswith(".txt") else name


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("task", nargs="?", help="task id or task file name")
    which.add_argument("--stdin", action="store_true", help="read task files (paths, or names in tasks/) from stdin, one per line")
    ap.add_argument("--workspace", help="workspace root (default: resolved workspace)")
    args = ap.parse_args(argv)
    if args.workspace:
        workspace = Path(args.workspace)
    else:
        from workspace_default import resolve_workspace
        workspace = resolve_workspace(migrate=False)
    if args.stdin:
        for name, word in file_dispositions(workspace, [ln.strip() for ln in sys.stdin if ln.strip()]):
            print(word, name)
        return 0
    try:
        print(task_disposition(workspace, _task_id(args.task)))
    except ValueError as e:
        print(f"task_disposition: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
