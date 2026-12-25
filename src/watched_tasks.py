#!/usr/bin/env python3
"""Which tasks are of a message that was only read (a room watched quietly), also when their files are gone.

The gateway writes a mark for such a task before it publishes it: `<state>/watched-tasks[.<instance>]/<token>`, a JSON
object with the task and the owner it is watched for. The mark, or the task's own headers, make it a watched one.

A task made from a watched one is one as well: its writer gives it the header `only_read: true` and a mark of its own
(`carry`), and the task its `parent_task` header names is asked too.

Whatever sends something because of a task asks here first (`only_read` with the task's id, `file_only_read` with
its file): a watched message's room gets nothing, and its owner only the note bound to them. Whoever may claim, show
or speak a file of `results/` asks `withheld`: the bridges through `proactive_routing`, the voice agent as a command.
A file about a watched task is nobody's to send: the gateway sets it aside.

CLI: python3 src/watched_tasks.py withheld --channel voice --state <dir> --tasks <dir> <file name>...
prints yes, no or unknown for each name, in order.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

try:  # the vendored package layout
    from . import agent_triggers, local_task_protocol, proactive_routing
    from .task_archive import find_task_file, task_id_from_filename
except ImportError:
    import agent_triggers
    import local_task_protocol
    import proactive_routing
    from task_archive import find_task_file, task_id_from_filename

REFUSED = ("this message was only sent to you to read: nothing about it goes to its room, and its owner is told only "
           "by the note your playbook makes. Nothing was sent")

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


def carry(state_dir: Path, task_id: str) -> None:
    """Mark a task made from a watched one, before its file is published. It is for no owner: only the task it was
    made from may tell one. Raises OSError when it cannot be marked; the task must then not be made."""
    path = mark_path(state_dir, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"task": task_id, "watched_for": ""}), encoding="utf-8")
    os.replace(tmp, path)


def _folders(tasks_dir: Path):
    """Every folder a task's file may be in, each opened first. Raises OSError for one that is there and cannot be
    looked into: the lookups themselves take such a folder for an empty one."""
    archive = Path(tasks_dir) / "archive"
    for folder in (Path(tasks_dir), Path(tasks_dir) / "processed", archive):
        try:
            with os.scandir(folder) as entries:
                next(entries, None)
        except (FileNotFoundError, NotADirectoryError):
            continue
        yield folder
    for month in local_task_protocol.archive_subdirs(archive):
        try:
            with os.scandir(archive / month) as entries:
                next(entries, None)
        except (FileNotFoundError, NotADirectoryError):
            continue
        yield archive / month


def folder_unreadable(tasks_dir: Path) -> bool:
    """Whether a folder of tasks cannot be looked into, so that no task is known to have no file."""
    try:
        for folder in _folders(tasks_dir):
            try:
                os.lstat(folder / "task-none.txt")      # a folder may list its names and still not be entered
            except FileNotFoundError:
                pass
    except OSError:
        return True
    return False


def _look_up(tasks_dir: Path, task_id: str) -> "Path | None":
    """The task's file, None when every folder was looked into and none has it; OSError when one could not be."""
    if not local_task_protocol.valid_archive_lookup_id(task_id):
        return None         # no file has such a name
    path = find_task_file(tasks_dir, task_id) or local_task_protocol.find_archived_task(tasks_dir, task_id)
    if path is not None:
        return path
    for folder in _folders(tasks_dir):
        try:
            os.lstat(folder / f"{task_id}.txt")
            return folder / f"{task_id}.txt"
        except FileNotFoundError:
            continue
    return None


_VANISHED, _DARK = object(), object()


def _words_of(tasks_dir: Path, task_id: str, path: "Path | None"):
    """The text of the task's file (`path`, else the one found); None when no folder has one. A file that was found and
    is gone when it is read has moved, most likely to the archive: it is looked up once more, and _VANISHED when that
    fails too. OSError when it or a folder cannot be read."""
    found = False
    for _ in range(2):
        if path is not None:
            try:
                os.lstat(path)
            except (FileNotFoundError, NotADirectoryError):
                path = None         # archived since it was named
        here, path = path or _look_up(tasks_dir, task_id), None
        if here is None:
            break
        try:
            return here.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            found = True
    return _VANISHED if found else None


PARENTS_MAX = 16


def only_read(state_dir: Path, tasks_dir: Path, task_id: str, path: "Path | None" = None) -> "bool | None":
    """Whether the task is of a message that was only read. None when it has no mark, and its own file (`path`, else
    the one found) is there and cannot be read, is empty, or went away while it was read, or a folder it may be in
    cannot be looked into. Every folder looked into and no such file is False. A sender goes on only at False."""
    said = _only_read(Path(state_dir), Path(tasks_dir), task_id, path, PARENTS_MAX)
    return None if said in (_VANISHED, _DARK) else said


def _only_read(state_dir: Path, tasks_dir: Path, task_id: str, path: "Path | None", parents: int):
    """`only_read`, with two of the unknowns told apart: _VANISHED, which the next pass decides, and _DARK, a folder
    that cannot be looked into."""
    try:
        os.lstat(mark_path(state_dir, task_id))
        return True
    except (FileNotFoundError, NotADirectoryError):
        pass
    except (OSError, ValueError):
        return True
    try:
        text = _words_of(tasks_dir, task_id, path)
    except OSError:
        return _DARK if folder_unreadable(tasks_dir) else None
    if text is None:
        return False
    if text is _VANISHED:
        return _VANISHED
    if not text.strip():
        return None
    headers = local_task_protocol.parse_task_headers(text).headers
    if agent_triggers.read_only_message(headers) or headers.get("only_read") == "true":
        return True
    # A parent whose file is lost or cannot be read is no fault of this task's: holding for it would keep an ordinary
    # answer back for good. A folder that cannot be looked into is waited out, as for the task itself.
    parent = headers.get("parent_task") or ""
    if not parents or not local_task_protocol.valid_archive_lookup_id(parent) or parent == task_id:
        return False
    said = _only_read(state_dir, tasks_dir, parent, None, parents - 1)
    return said if said is True or said in (_VANISHED, _DARK) else False


def file_only_read(task_file, state_dir: "Path | None" = None) -> "bool | None":
    """`only_read` for a task named by its file, live or archived; its marks are in the state folder beside `tasks/`."""
    path = Path(task_file).absolute()
    tasks = next((d for d in path.parents if d.name == "tasks"), path.parent)
    task_id = task_id_from_filename(path.name) or path.stem
    return only_read(state_dir or tasks.parent / "state", tasks, task_id, path)


def _named_tasks(name: str) -> list:
    """The tasks a file's name may say it is about: a result's own, or a proactive message's; without the shared
    grammar, with and without a trailing time stamp. A shorter number belongs to the id: without it the name would
    be another task's."""
    if name.startswith("task-"):
        return [name.removesuffix(".txt")]
    about = proactive_routing.about_task(name)
    if about:
        return [about]
    stem = _TAGS_RE.sub("", name)
    if stem.startswith(OWNER_MENTION_PREFIX):
        return [stem[len(OWNER_MENTION_PREFIX):]]
    at = stem.find("task-")
    return [stem[at:], re.sub(r"-{1,2}\d{10,}\Z", "", stem[at:])] if at >= 0 else []


def names_watched_task(name, state_dir: Path, tasks_dir: Path) -> "bool | None":
    """Whether a result or a proactive file is about a task that was only read; None when that cannot be told."""
    said = [only_read(state_dir, tasks_dir, task_id) for task_id in _named_tasks(Path(name).name)]
    return True if True in said else None if None in said else False


def withheld(name, state_dir: Path, tasks_dir: Path, channel: str) -> "bool | None":
    """Whether `channel` must leave a file of `results/` alone: it is about a message that was only read, or it is
    an owner notice, well formed or not, which only its own bridge can check. None when that cannot be told."""
    if proactive_routing.is_owner_notice(name) and channel != proactive_routing.OWNER_NOTICE_BRIDGE:
        return True
    return names_watched_task(name, state_dir, tasks_dir)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["withheld"])
    ap.add_argument("names", nargs="+")
    ap.add_argument("--channel", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--tasks", required=True)
    args = ap.parse_args(argv)
    for name in args.names:
        print({True: "yes", False: "no"}.get(withheld(name, Path(args.state), Path(args.tasks), args.channel), "unknown"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
