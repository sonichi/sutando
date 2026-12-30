#!/usr/bin/env python3
"""A task the core handed to an in-session background agent, for a bounded time.

The core may delegate a queued task to a background subagent (docs/subagent-delegation.md).
The task file correctly stays in tasks/ until that agent writes the result, so the Stop
hook would report it as unprocessed at every turn end. A delegation marker says "handed
off at T for S seconds"; while it is live the hook does not report the task, and once it
expires the task blocks again, so an agent that died is still caught. A marker covers only
the turn it was written for: a task file rewritten after it (a wake turn) reads as undelegated.
The task watcher's switch-card intercept (src/switch_card_intercept.py) takes the same marker
(`acquire`, never over another holder's live one) while it answers a task in code, so the hook
never hands that task to the core as well, and gives back only its own (`release`).

    python3 src/task_delegation.py mark <task-file-or-id> [--ttl SECONDS] [--workspace DIR]
    python3 src/task_delegation.py check <task-file-or-id> [--task-file PATH] [--workspace DIR]
    python3 src/task_delegation.py clear <task-file-or-id> [--workspace DIR]
    python3 src/task_delegation.py holder <task-file-or-id> [--task-file PATH] [--deliveries DIR] [--workspace DIR]

Writer contract (this module is the only writer): one JSON file per task under
<workspace>/state/task-delegations/, written atomically (temp file + os.replace), TTL
bounded to [1, MAX_TTL_S]. `mark` exits 0 on a durable write and 1 when it could not
write (the task then keeps blocking, which is the safe side). `check` exits 0 only for a
live marker; absent, unreadable, malformed, expired, future-dated, or older than the task
file (or no task file) is 1. Usage error: 2. `holder` prints the holder and exits 0, exits 1
when none holds it, and 3 when the worker store cannot be read (held: undecidable, not absent).

`holder()` is the one "is this task held" predicate for every reader of tasks/ (the Stop
hook through the `holder` command, scripts/unanswered-tasks.py, the orphan classifier): a worker
named by the caller's injected lookup, else BACKGROUND_HOLDER for a live marker, else None.
The `holder` command injects the router sentinel lookup only when given `--deliveries`.
A published result clears its task's marker (src/result_publish.py).
`agent_may_be_at_work()` is asked before a task is announced to the session (task_disposition.py --held).

This is distinct from a worker-pool delivery sentinel (src/delivery/task_dispatch.py):
that hands a task to another runtime instance with no expiry, and notifiers route on it.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from file_lock import lock_fd  # noqa: E402
from local_task_protocol import valid_archive_lookup_id  # noqa: E402

DEFAULT_TTL_S = 1800
MAX_TTL_S = 4 * 3600
# Clock skew tolerated before a delegated_at in the future reads as malformed.
_FUTURE_SLACK_S = 5.0
_MAX_MARKER_BYTES = 4096
_MARKER_RETRIES = 3 if os.name == "nt" else 0
SUBDIR = Path("state") / "task-delegations"
BACKGROUND_HOLDER = "background-agent"
WORKER_HOLDER = "worker"


def _finite(v) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:  # an int too large for a float, e.g. 10**400
        return False


def _task_id(arg: str) -> str:
    name = Path(arg).name
    return name[:-4] if name.endswith(".txt") else name


def _dir(workspace) -> Path:
    return Path(workspace) / SUBDIR


def marker_path(workspace, task_id: str) -> Path:
    if not valid_archive_lookup_id(task_id):
        raise ValueError(f"not a task id: {task_id!r}")
    return _dir(workspace) / f"{task_id}.json"


@contextlib.contextmanager
def _store_lock(d: Path, *, create: bool = True):
    """Every marker write and removal holds this one lock, so check-then-write is one step.
    Yields False, without locking, when the store does not exist and create is False."""
    if create:
        d.mkdir(parents=True, exist_ok=True)
    elif not d.is_dir():
        yield False
        return
    fd = os.open(d.parent / f"{d.name}.lock", os.O_CREAT | os.O_RDWR, 0o600)  # beside the store, not in it
    try:
        lock_fd(fd)
        yield True
    finally:
        os.close(fd)


def mark(workspace, task_id: str, ttl_s: float = DEFAULT_TTL_S, *, now: float | None = None) -> Path:
    """Record the delegation atomically; raises ValueError on a bad id/TTL, OSError on a failed write."""
    if not _finite(ttl_s) or not 1 <= ttl_s <= MAX_TTL_S:
        raise ValueError(f"ttl must be between 1 and {MAX_TTL_S} seconds")
    path = marker_path(workspace, task_id)
    with _store_lock(path.parent):
        _write(path, task_id, ttl_s, time.time() if now is None else now)
    return path


def _write(path: Path, task_id: str, ttl_s: float, now: float) -> str:
    _prune_expired(path.parent, now)
    token = uuid.uuid4().hex
    body = json.dumps({"task_id": task_id, "task_file": f"tasks/{task_id}.txt",
                       "delegated_at": now, "ttl_s": float(ttl_s), "lease_token": token},
                      separators=(",", ":"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{task_id}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        _retry_marker_io(os.replace, tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return token


def is_delegated(workspace, task_id: str, *, task_file=None, now: float | None = None) -> bool:
    """True only for a well-formed, unexpired marker written after the task file's last change
    (default <workspace>/tasks/<id>.txt); anything else, a missing task file included, is False."""
    try:
        path = marker_path(workspace, task_id)
        if path.stat().st_size > _MAX_MARKER_BYTES:
            return False
        d = json.loads(path.read_text(encoding="utf-8"))
        task_mtime = Path(task_file or Path(workspace) / "tasks" / f"{task_id}.txt").stat().st_mtime
    except (OSError, ValueError):
        return False
    if not isinstance(d, dict) or d.get("task_id") != task_id:
        return False
    at, ttl = d.get("delegated_at"), d.get("ttl_s")
    if not (_finite(at) and _finite(ttl)) or not 1 <= ttl <= MAX_TTL_S or at < task_mtime:
        return False
    age = (time.time() if now is None else now) - at
    return -_FUTURE_SLACK_S <= age < ttl


def agent_may_be_at_work(workspace, task_id: str, *, task_file=None, since: float | None = None,
                         now: float | None = None) -> bool:
    """The one rule before a task goes out again: may a background agent of this session still work on it? `since`: when the
    session's process began; its agents live in it, so a marker from before that is a dead agent's. A marker that can't be
    read holds for DEFAULT_TTL_S from its last write: doing it twice is worse than half an hour's wait. OSError propagates."""
    path = marker_path(workspace, task_id)
    now = time.time() if now is None else now
    try:
        written = path.stat().st_mtime
        if since is not None and written < since:
            return False
        d = _read_marker(path)
    except FileNotFoundError:
        return False
    except ValueError:
        return now - written < DEFAULT_TTL_S
    if not isinstance(d, dict) or d.get("task_id") != task_id or not (_finite(d.get("delegated_at")) and _finite(d.get("ttl_s"))):
        return now - written < DEFAULT_TTL_S
    return is_delegated(workspace, task_id, task_file=task_file, now=now)


def holder(workspace, task_id: str, *, task_file=None, worker_holder=None,
           include_background: bool = True, now: float | None = None) -> str | None:
    """Who holds the task: the injected worker lookup's answer, else BACKGROUND_HOLDER for a
    live marker, else None. Errors from worker_holder propagate (unreadable is not absent)."""
    if worker_holder is not None:
        held = worker_holder(workspace, task_id)
        if held is not None:
            return held
    if include_background and is_delegated(workspace, task_id, task_file=task_file, now=now):
        return BACKGROUND_HOLDER
    return None


def acquire(workspace, task_id: str, ttl_s: float = DEFAULT_TTL_S, *, task_file=None,
            now: float | None = None) -> str | None:
    """Mark the task only when no live marker holds it and return its opaque release token.
    Return None when another holder's live marker stands. A failed write raises."""
    if not _finite(ttl_s) or not 1 <= ttl_s <= MAX_TTL_S:
        raise ValueError(f"ttl must be between 1 and {MAX_TTL_S} seconds")
    path = marker_path(workspace, task_id)
    with _store_lock(path.parent):
        if is_delegated(workspace, task_id, task_file=task_file, now=now):
            return None
        now = time.time() if now is None else now
        return _write(path, task_id, ttl_s, now)


def _valid_token(token) -> bool:
    return (isinstance(token, str) and len(token) == 32
            and all(c in "0123456789abcdef" for c in token))


def release(workspace, task_id: str, token: str | float) -> bool:
    """Clear only the matching lease; timestamp tokens apply solely to legacy markers."""
    path = marker_path(workspace, task_id)
    with _store_lock(path.parent, create=False) as store:
        if not store:
            return False
        try:
            d = _read_marker(path)
        except (OSError, ValueError):
            return False
        if not isinstance(d, dict) or d.get("task_id") != task_id:
            return False
        if "lease_token" in d:
            matches = (_valid_token(token) and _valid_token(d["lease_token"])
                       and d["lease_token"] == token)
        else:
            matches = (_finite(token) and _finite(d.get("delegated_at"))
                       and d["delegated_at"] == token)
        if not matches:
            return False
        return _unlink(path)


def _read_marker(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def clear(workspace, task_id: str) -> bool:
    path = marker_path(workspace, task_id)
    with _store_lock(path.parent, create=False) as store:
        return _unlink(path) if store else False


def _unlink(path: Path) -> bool:
    try:
        _retry_marker_io(path.unlink)
        return True
    except FileNotFoundError:
        return False


def _retry_marker_io(operation, *args) -> None:
    # Readers can briefly block replacement or deletion on Windows. Keep the store
    # lock from the ownership check through the last attempt.
    retries = _MARKER_RETRIES
    while True:
        try:
            operation(*args)
            return
        except PermissionError:
            if not retries:
                raise
            retries -= 1
            time.sleep(0.02)


def _sentinel_lookup(deliveries):
    """The CLI's injected worker lookup: a router sentinel under `deliveries` (task_dispatch's contract)."""
    try:
        from delivery.task_dispatch import worker_holds
    except ImportError:  # a bundle without the dispatcher has no router, so no worker holds
        return None
    return lambda _ws, task_id: WORKER_HOLDER if worker_holds(deliveries, f"{task_id}.txt") else None


def _prune_expired(d: Path, now: float) -> None:
    # Keeps the store bounded: markers expired a day ago carry no signal; pruning is best effort.
    for p in d.glob("*.json"):
        try:
            if now - p.stat().st_mtime > MAX_TTL_S + 86400:
                p.unlink()
        except OSError:
            pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("mark", "check", "clear", "holder"):
        p = sub.add_parser(name)
        p.add_argument("task", help="task file path or task id")
        p.add_argument("--workspace", help="workspace root (default: resolved workspace)")
        if name == "holder":
            p.add_argument("--deliveries", help="router sentinel root to consult first (default: none)")
        if name in ("check", "holder"):
            p.add_argument("--task-file", help="the task file the marker must postdate "
                                               "(default: <workspace>/tasks/<id>.txt)")
        if name == "mark":
            p.add_argument("--ttl", type=float, default=DEFAULT_TTL_S,
                           help=f"seconds the hand-off stays live (1..{MAX_TTL_S}, default {DEFAULT_TTL_S})")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 0 if e.code == 0 else 2
    if a.workspace:
        ws = Path(a.workspace)
    else:
        from workspace_default import resolve_workspace
        ws = resolve_workspace(migrate=False)
    tid = _task_id(a.task)
    try:
        if a.cmd == "check":
            return 0 if is_delegated(ws, tid, task_file=a.task_file) else 1
        if a.cmd == "holder":
            lookup = _sentinel_lookup(a.deliveries) if a.deliveries else None
            try:
                held = holder(ws, tid, task_file=a.task_file, worker_holder=lookup)
            except OSError as e:
                print(f"task_delegation: holder undecidable ({e}); treat the task as held", file=sys.stderr)
                return 3
            if held is None:
                return 1
            print(held)
            return 0
        if a.cmd == "clear":
            clear(ws, tid)
            return 0
        print(mark(ws, tid, a.ttl))
        return 0
    except ValueError as e:
        print(f"task_delegation: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"task_delegation: could not write the marker ({e}); the task keeps blocking", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
