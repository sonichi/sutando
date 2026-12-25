#!/usr/bin/env python3
"""Which tasks are of a message that was only read (a room watched quietly), also when their files are gone.

The gateway writes a mark for such a task before it publishes it: `<state>/watched-tasks[.<instance>]/<token>`, a JSON
object with the owner it is watched for. The mark, or the task's own headers, make it a watched one.

A task made from a watched one is one as well: its writer gives it the header `only_read: true` and a mark of its own
(`carry`), and the task its `parent_task` header names is asked too.

Whatever sends something because of a task asks here first (`only_read` with the task's id, `file_only_read` with
its file): a watched message's room gets nothing, and its owner only the note bound to them.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

try:  # the vendored package layout
    from . import agent_triggers, local_task_protocol
    from .task_archive import find_task_file, task_id_from_filename
except ImportError:
    import agent_triggers
    import local_task_protocol
    from task_archive import find_task_file, task_id_from_filename

REFUSED = ("this message was only sent to you to read: nothing about it goes to its room, and its owner is told only "
           "by the note your playbook makes. Nothing was sent")


def token(task_id: str) -> str:
    """The name of a task's mark, and of what is queued from its result."""
    return f"watched-{hashlib.sha256(task_id.encode('utf-8')).hexdigest()[:24]}"


def marks_dir(state_dir: Path, instance_suffix: str = "") -> Path:
    return Path(state_dir) / f"watched-tasks{instance_suffix}"


def mark_path(state_dir: Path, task_id: str) -> Path:
    """Where a task's mark is; a named gateway instance's task says the instance (`task-<instance>~<id>`)."""
    head, tilde, _rest = task_id.partition("~")
    return marks_dir(state_dir, f".{head.removeprefix('task-')}" if tilde else "") / token(task_id)


def carry(state_dir: Path, task_id: str) -> None:
    """Mark a task made from a watched one, before its file is published. It is for no owner: only the task it was
    made from may tell one. Raises OSError when it cannot be marked; the task must then not be made."""
    path = mark_path(state_dir, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"task": task_id, "watched_for": ""}), encoding="utf-8")
    os.replace(tmp, path)


PARENTS_MAX = 16


def only_read(state_dir: Path, tasks_dir: Path, task_id: str, path: "Path | None" = None,
              parents: int = PARENTS_MAX) -> "bool | None":
    """Whether the task is of a message that was only read; None when it has no mark and its own file (`path`, else
    the one found) is there and cannot be read. No such file is False. A sender goes on only at False."""
    try:
        os.lstat(mark_path(state_dir, task_id))
        return True
    except (FileNotFoundError, NotADirectoryError):
        pass
    except (OSError, ValueError):
        return True
    try:
        path = path or find_task_file(tasks_dir, task_id) or local_task_protocol.find_archived_task(tasks_dir, task_id)
    except OSError:         # a folder's fault, not this task's: as where no such file is found
        path = None
    if path is None:
        return False
    try:
        headers = local_task_protocol.parse_task_headers(path.read_text(encoding="utf-8", errors="replace")).headers
    except FileNotFoundError:
        return False
    except OSError:
        return None
    if agent_triggers.read_only_message(headers) or headers.get("only_read") == "true":
        return True
    # A parent that cannot be read is no fault of this task's: only one known to be watched counts.
    parent = headers.get("parent_task") or ""
    return bool(parents and local_task_protocol.valid_archive_lookup_id(parent) and parent != task_id
                and only_read(state_dir, tasks_dir, parent, parents=parents - 1) is True)


def file_only_read(task_file, state_dir: "Path | None" = None) -> "bool | None":
    """`only_read` for a task named by its file, live or archived; its marks are in the state folder beside `tasks/`."""
    path = Path(task_file).absolute()
    tasks = next((d for d in path.parents if d.name == "tasks"), path.parent)
    task_id = task_id_from_filename(path.name) or path.stem
    return only_read(state_dir or tasks.parent / "state", tasks, task_id, path)
