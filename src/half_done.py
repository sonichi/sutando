#!/usr/bin/env python3
"""Which open tasks may be half done: a turn on them was cut off in the middle, so what is done must not be done twice.

One small record per task at <workspace>/state/half-done/<task>.json: the run, since when, whose session, whether a turn on it
was cut off (`cut`) or is only under way, and whether a subagent had it (`agent`). No message text. A task gets one when its
file is named in a tool call or its text is shown to the session, not when the session is only told of it. This file is the only reader and writer; the
task-watch Mod and the Stop hook (check-pending-tasks.sh) call it.

    half_done.py [--workspace DIR] [--agent] begin <task>...   this session, or a subagent of it, has begun with them
    half_done.py [--workspace DIR] cut [<task>...]   an error or a person's Stop ended the turn: these, or all it had under way
    half_done.py [--workspace DIR] end [<task>...]   it ended by itself: these, or all it had under way; a cut stays until the task
                                                     is closed, and so does what a subagent had or goes on with (task_delegation)
    half_done.py [--workspace DIR] started           this session starts: what its last process had under way was cut off
    half_done.py [--workspace DIR] which <task>...   prints those of them that may be half done, one per line
    half_done.py [--workspace DIR] line <task>...    prints the sentence for them, or nothing

A record under way counts for every session but its own, since a task can go to another one when its session dies; that one
never clears it before the task is closed. One
that can't be read counts as cut off: rather a warning too many. Exit 1 when a record could not be written.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from connections import task_home
from local_task_protocol import split_run_id, valid_archive_lookup_id
from seat_guard import session_seat
from task_delegation import is_delegated
from task_disposition import ANSWERED, CLAIMED, PENDING, task_dispositions
from workspace_default import resolve_workspace, status_path, write_status

FOLDER = "half-done"
#: A task that left the folder unanswered can be put back, as the owner can with one the orphan check archived; its record goes after this.
GONE_S = 30 * 24 * 3600


def line(names) -> str:
    """What goes with such tasks; the Mod's cutOffLine says the same."""
    return (f"A turn on {', '.join(names)} was cut off in the middle: look at what is already done, and whether it is still running, before you go on, and send or "
            "post nothing a second time. If all of it is done, only write its result.")


def _id(name: str) -> str:
    stem = Path(name).name
    return stem[:-4] if stem.endswith(".txt") else stem


def _path(workspace: Path, name: str) -> "Path | None":
    """All runs of one task share a record: a newer run starts on what the one before left."""
    task = _id(name)
    try:
        return status_path(f"{FOLDER}/{split_run_id(task)[0]}.json", workspace) if valid_archive_lookup_id(task) else None
    except ValueError:
        return None                             # no run of anything


def _file(workspace: Path, name: str) -> Path:
    return task_home(_id(name), workspace)["tasks"] / f"{_id(name)}.txt"


def _read(path: Path) -> "dict | None":
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        rec = None
    return {**rec, "cut": rec.get("cut") is not False} if isinstance(rec, dict) and isinstance(rec.get("task"), str) else {"task": "", "cut": True}


def _write(workspace: Path, name: str, by: str, cut: bool, agent: bool = False) -> None:
    path = _path(workspace, name)
    if path is None:
        return
    old = _read(path) or {}
    cut = cut or bool(old) and old.get("by") != by         # taken over from a session that was in the middle of it
    if cut or not old.get("cut"):
        write_status(f"{FOLDER}/{path.name}", {"task": _id(name), "since": old.get("since") or time.time(), "by": by, "cut": cut,
                                               **({"agent": True} if agent or old.get("agent") else {})}, workspace)


def _records(workspace: Path) -> list:
    return [(p, r) for p in sorted(status_path(FOLDER, workspace).glob("*.json")) if (r := _read(p)) is not None]


def tidy(workspace: Path, now: "float | None" = None) -> None:
    """Drops the records of answered tasks, and after GONE_S of those that left the folder unanswered."""
    records = _records(workspace)
    state = task_dispositions(workspace, [r["task"] for _, r in records])
    for path, rec in records:
        now_is = state.get(rec["task"])
        try:
            old = (now or time.time()) - path.stat().st_mtime > GONE_S
        except FileNotFoundError:               # another session was faster
            continue
        if now_is == ANSWERED or now_is not in (PENDING, CLAIMED) and old:
            path.unlink(missing_ok=True)


def _tidy_if_it_can(workspace: Path) -> None:
    """A clean-up that fails takes nothing back: what was to be written is written."""
    try:
        tidy(workspace)
    except Exception as e:  # noqa: BLE001 - it runs again at the next write
        print(f"half_done: old records stay for now: {e}", file=sys.stderr)


def end(workspace: Path, names, by: str) -> None:
    for name in names:
        path = _path(workspace, name)
        rec = _read(path) if path else None
        if rec and (not rec["cut"] and rec.get("by") == by and not rec.get("agent") and not is_delegated(workspace, _id(name), task_file=_file(workspace, name)) or task_dispositions(workspace, [_id(name)]).get(_id(name)) == ANSWERED):
            path.unlink(missing_ok=True)


def _under_way(workspace: Path, by: str) -> list:
    return [rec["task"] for _, rec in _records(workspace) if not rec["cut"] and rec.get("by") == by]


def which(workspace: Path, names, by: str) -> list:
    found = []
    for name in names:
        path = _path(workspace, name)
        rec = _read(path) if path else None
        if rec and (rec["cut"] or rec.get("agent") or rec.get("by") != by):
            found.append(name)
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    # Before the word: older Pythons (3.9 up to early 3.12s) take no option between it and the names.
    ap.add_argument("--workspace")
    ap.add_argument("do", choices=("begin", "cut", "end", "started", "which", "line"))
    ap.add_argument("tasks", nargs="*")
    ap.add_argument("--agent", action="store_true", help="with begin: a subagent has them, which may go on after the turn")
    a = ap.parse_args(argv)
    ws = Path(a.workspace) if a.workspace else resolve_workspace(migrate=False)
    by = session_seat()
    try:
        if a.do in ("begin", "cut", "started"):
            for name in a.tasks or ([] if a.do == "begin" else _under_way(ws, by)):
                _write(ws, name, by, a.do != "begin", a.agent)
            _tidy_if_it_can(ws)
        elif a.do == "end":
            end(ws, a.tasks or _under_way(ws, by), by)
        else:
            found = which(ws, a.tasks, by)
            if found:
                print(line([Path(n).name for n in found]) if a.do == "line" else "\n".join(found))
    except OSError as e:
        print(f"half_done: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
