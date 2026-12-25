#!/usr/bin/env python3
"""Which tasks are of a message that was only read (a room watched quietly), also when their files are gone.

The gateway writes a mark for such a task before it publishes it: `<state>/watched-tasks[.<instance>]/<token>`, a JSON
object with the task and the owner it is watched for. The mark, or the task's own headers, make it a watched one.

Every bridge that may claim a `results/proactive-*.txt` file asks `names_watched_task` before it does, through
`proactive_routing`; the voice agent asks it as a command. A file about a watched task is nobody's to send: the
gateway sets it aside.

CLI: python3 src/watched_tasks.py proactive <file name> --state <dir> --tasks <dir>    prints yes or no
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from pathlib import Path

try:  # the vendored package layout
    from . import agent_triggers, local_task_protocol, proactive_routing
    from .task_archive import find_task_file
except ImportError:
    import agent_triggers
    import local_task_protocol
    import proactive_routing
    from task_archive import find_task_file

OWNER_MENTION_PREFIX = "proactive-owner-mention-"
_TAGS_RE = re.compile(r"(?:\.by-[a-z0-9-]+)?(?:\.to-[a-z0-9_-]+)?\.txt\Z")


def token(task_id: str) -> str:
    """The name of a task's mark, and of what is queued from its result."""
    return f"watched-{hashlib.sha256(task_id.encode('utf-8')).hexdigest()[:24]}"


def marks_dir(state_dir: Path, instance_suffix: str = "") -> Path:
    return Path(state_dir) / f"watched-tasks{instance_suffix}"


def mark_path(state_dir: Path, task_id: str) -> Path:
    """Where a task's mark is; a named gateway instance's task says the instance (`task-<instance>~<id>`)."""
    head, tilde, _rest = task_id.partition("~")
    return marks_dir(state_dir, f".{head.removeprefix('task-')}" if tilde else "") / token(task_id)


def remove_mark(state_dir: Path, task_id: str) -> None:
    """Only for a caller that knows nothing of the task can still be sent (the gateway's _sweep_watched_marks)."""
    mark_path(state_dir, task_id).unlink(missing_ok=True)


def only_read(state_dir: Path, tasks_dir: Path, task_id: str) -> "bool | None":
    """Whether the task is of a message that was only read; None when it has no mark and its file cannot be read."""
    try:
        os.lstat(mark_path(state_dir, task_id))
        return True
    except (FileNotFoundError, NotADirectoryError):
        pass
    except (OSError, ValueError):
        return True
    path = find_task_file(tasks_dir, task_id) or local_task_protocol.find_archived_task(tasks_dir, task_id)
    if path is None:
        return False
    try:
        headers = local_task_protocol.parse_task_headers(path.read_text(encoding="utf-8", errors="replace")).headers
    except OSError:
        return None
    return agent_triggers.read_only_message(headers)


def _named_tasks(name: str) -> list:
    """The tasks a proactive file's name may say it is about; without the shared grammar, with and without a
    trailing number, as either may be the id."""
    about = proactive_routing.about_task(name)
    if about:
        return [about]
    stem = _TAGS_RE.sub("", name)
    if stem.startswith(OWNER_MENTION_PREFIX):
        return [stem[len(OWNER_MENTION_PREFIX):]]
    at = stem.find("task-")
    return [stem[at:], re.sub(r"-{1,2}\d+\Z", "", stem[at:])] if at >= 0 else []


def names_watched_task(name, state_dir: Path, tasks_dir: Path) -> "bool | None":
    """Whether a proactive file is about a task that was only read; None when that cannot be told."""
    said = [only_read(state_dir, tasks_dir, task_id) for task_id in _named_tasks(Path(name).name)]
    return True if True in said else None if None in said else False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["proactive"])
    ap.add_argument("name")
    ap.add_argument("--state", required=True)
    ap.add_argument("--tasks", required=True)
    args = ap.parse_args(argv)
    print("no" if names_watched_task(args.name, Path(args.state), Path(args.tasks)) is False else "yes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
