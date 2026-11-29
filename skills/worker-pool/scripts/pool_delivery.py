#!/usr/bin/env python3
"""Delivery-side half of the worker pool: read one recipient's own folder.

Stage 1 of docs/worker-pool-design.md. A recipient — the core, or later a
worker — receives work as *sentinels* in `deliveries/<recipient>/`:

    tasks/<task-id>.txt                      the payload; immutable, never copied
    deliveries/<me>/<task-id>.txt            a sentinel; existing IS the assignment, its content the lease
    deliveries/<me>/<task-id>.accepted       the same sentinel, suffix substituted
    deliveries/<me>/archive/<sentinel>       a finished task's sentinel, moved; never read as owed

Creating the sentinel assigns (the router's job, not this module's). Renaming it
records that the ASSIGNED recipient accepted the work — a worker never selects
its own, so nothing is claimed here. The rename is atomic and exclusive, so a
losing racer sees OSError and walks away. Nothing here writes a sentinel, reads another recipient's folder, or
selects work that was not delivered.

This module is intentionally free of any watcher, session or transport concern:
it is the logic a reader needs, so the same rules hold whether events arrive by
fswatch, by poll, or not at all.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import logging
import math
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
# helpers live in the core; repo root is parents[3] from this directory
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

from workspace_default import resolve_workspace  # noqa: E402

from delivery.task_dispatch import find_ready_result  # noqa: E402
from task_disposition import ANSWERED, ARCHIVED, MISSING, task_disposition  # noqa: E402
from pool_record import (RECIPIENT, DONE_STAGE, PENDING_STAGE,  # noqa: E402
                         RecipientAliasError, RecordState, read_record_state, record_path, require_own_dir,
                         require_recipient, workers_root)

# `.txt` because the watcher that wakes a worker emits for no other extension.
PENDING_SUFFIX = ".txt"
ACCEPTED_SUFFIX = ".accepted"
# Sentinels written before the rename. Recognised so work already accepted under
# the old name is never re-delivered; nothing writes this suffix.
LEGACY_ACCEPTED_SUFFIX = ".claimed"
# Not a sentinel: the regex below never matches it, so listings skip it.
LOCK_NAME = ".lock"
# A folder holding this file takes claims, not deliveries: the core's held-readers count
# its sentinels, but the router never reads it as a recipient committed to the task.
NON_EXCLUSIVE_MARKER = ".non-exclusive"
# Where a finished task's sentinels go. Readers list only the folder's top level.
ARCHIVE_DIR = "archive"
# `prune_spent` removes archived sentinels older than this, so `archive/` stays bounded.
ARCHIVE_MAX_AGE_DAYS = 14

# One suffix, substituted never appended: an accepted sentinel must not still
# read as pending, or a reader re-takes its own in-flight work.

# `~`: the bridge encodes a channel instance into the id (task-<inst>~<id>).
_SENTINEL = re.compile(
    r"^(?P<id>task-[A-Za-z0-9_~-]+?)(?:\.txt|(?P<accepted>\.accepted|\.claimed))$")

# RECIPIENT, the record layout and the record predicate are imported above:
# the gateway bridge reads what this module writes, so both bind one contract.

# The lease a sentinel carries: when the router delivered it and for how long that hand-off counts.
LEASE_MANIFEST = Path(__file__).resolve().parents[1] / "manifest.json"
LEASE_TTL_KEY = "WORKER_POOL_DELIVERY_TTL_S"
LEASE_MODE_KEY = "WORKER_POOL_DELIVERY_EXPIRY"
DEFAULT_LEASE_TTL_S = 4 * 3600
LEASE_MODES = ("warn", "enforce")
# Refusing leaves an expired task in neither lane; flips only in the PR that adds its hand-back/renewal path.
ENFORCE_AVAILABLE = False
_MAX_LEASE_BYTES = 4096
# Clock skew tolerated before a delivered_at in the future reads as implausible.
_LEASE_FUTURE_SLACK_S = 5.0
# Lease verdicts: only LEASE_LIVE is a current delegation.
LEASE_LIVE, LEASE_EXPIRED, LEASE_LEGACY, LEASE_UNREADABLE = "live", "expired", "legacy", "unreadable"


def lease_ttl_s(environ=None) -> int:
    """Seconds a new delivery stays current (env > manifest); a missing or bad value is the default."""
    import skill_config
    try:
        v = int(skill_config.config_value(LEASE_TTL_KEY, LEASE_MANIFEST, environ=environ))
    except ValueError:
        return DEFAULT_LEASE_TTL_S
    return v if v > 0 else DEFAULT_LEASE_TTL_S


def lease_mode(environ=None) -> str:
    """"warn" or "enforce" (env > manifest); anything else is "warn". "enforce" also reads as
    "warn", with a logged warning, while ENFORCE_AVAILABLE is False."""
    import skill_config
    v = skill_config.config_value(LEASE_MODE_KEY, LEASE_MANIFEST, environ=environ).lower()
    v = v if v in LEASE_MODES else "warn"
    if v == "enforce" and not ENFORCE_AVAILABLE:
        logging.getLogger(__name__).warning("pool_delivery: lease enforce unavailable %s", json.dumps(
            {"event": "pool_delegation_enforce_unavailable", "requested_mode": v, "mode": "warn"},
            sort_keys=True))
        return "warn"
    return v


def lease_body(now: float, ttl_s: int) -> bytes:
    return json.dumps({"delivered_at": round(float(now), 3), "ttl_s": int(ttl_s)},
                      separators=(",", ":")).encode("utf-8")


def lease_verdict(path, now: float) -> tuple[str, str]:
    """(verdict, detail) for the lease in the sentinel at `path`. An empty file is LEASE_LEGACY."""
    try:
        with open(path, "rb") as f:
            raw = f.read(_MAX_LEASE_BYTES + 1)
    except OSError as e:
        return LEASE_UNREADABLE, type(e).__name__
    if not raw.strip():
        return LEASE_LEGACY, "no lease"
    try:
        return _judge_lease(raw, now)
    except Exception as e:  # noqa: BLE001 - no malformed lease may raise past the verdict
        return LEASE_UNREADABLE, f"malformed lease ({type(e).__name__}: {e})"[:160]


def _lease_number(v) -> float:
    """A finite, representable JSON number; anything else raises."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise TypeError("not a number")
    f = float(v)
    if not math.isfinite(f):
        raise ValueError("not finite")
    return f


def _judge_lease(raw: bytes, now: float) -> tuple[str, str]:
    if len(raw) > _MAX_LEASE_BYTES:
        return LEASE_UNREADABLE, "oversized lease"
    d = json.loads(raw.decode("utf-8"))
    at, ttl = _lease_number(d["delivered_at"]), _lease_number(d["ttl_s"])
    if ttl <= 0 or at < 0 or at - now > _LEASE_FUTURE_SLACK_S:
        return LEASE_UNREADABLE, "implausible lease"
    if now >= at + ttl:
        return LEASE_EXPIRED, f"expired {int(now - at - ttl)}s ago"
    return LEASE_LIVE, f"{int(at + ttl - now)}s left"


def lease_allows(verdict: str, mode: str) -> bool:
    """Warn mode allows every verdict; enforce allows only a live lease."""
    return verdict == LEASE_LIVE or mode != "enforce"


class NotDelivered(Exception):
    """The sentinel named is absent, malformed, or not this recipient's."""


def parse_sentinel(name: str) -> tuple[str, bool] | None:
    """(task_id, accepted) for a sentinel filename, or None if it is not one."""
    m = _SENTINEL.match(name)
    if not m:
        return None
    return m.group("id"), m.group("accepted") is not None


def _root(workspace) -> Path:
    """`None` resolves through the one sanctioned helper — a second resolution
    path is how a reader and a writer end up in different trees."""
    return Path(workspace) if workspace is not None else resolve_workspace()


def deliveries_dir(workspace, recipient: str) -> Path:
    return _root(workspace) / "deliveries" / require_recipient(recipient)


def payload_path(workspace: Path, task_id: str) -> Path:
    return _root(workspace) / "tasks" / f"{task_id}{PENDING_SUFFIX}"


def archived_payload(workspace: Path, task_id: str) -> Path:
    return _root(workspace) / "tasks" / "archive" / f"{task_id}{PENDING_SUFFIX}"


def results_dir(workspace) -> Path:
    """Where every recipient's answers go. Named here so a caller that only
    composes the path (a spawner, a launcher) does not re-spell the layout."""
    return _root(workspace) / "results"


def result_path(workspace: Path, task_id: str) -> Path:
    return _root(workspace) / "results" / f"{task_id}.txt"


def done_flag(workspace: Path, recipient: str, task_id: str) -> Path:
    return record_path(workers_root(_root(workspace) / "state"), recipient,
                       task_id, DONE_STAGE)


def pending_flag(workspace: Path, recipient: str, task_id: str) -> Path:
    """The first stage of the same record: owned, result not yet published."""
    return record_path(workers_root(_root(workspace) / "state"), recipient,
                       task_id, PENDING_STAGE)


def is_done_flag(path) -> bool:
    """Completion evidence is a REGULAR file and nothing else: a directory or a
    symlink at the name is malformed state, and reading either as a finish
    invents a claimant.
    """
    return read_record_state(path) is RecordState.PRESENT


def _publish_record(dst: Path) -> None:
    # The recipient's folder and its `done/` must be this recipient's OWN: through
    # an alias the record would land under another recipient's name.
    require_own_dir(dst.parent.parent)
    require_own_dir(dst.parent)
    # Temp file + rename inside the same directory, so a concurrent reader sees
    # the name either absent or complete, never half-written.
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.", suffix=".tmp")
    os.close(fd)
    try:
        os.replace(tmp, dst)
    except OSError:
        os.unlink(tmp)
        raise


def mark_done(workspace, recipient: str, task_id: str, *, published: bool) -> Path:
    """Record `recipient`'s hold on `task_id`. The ONLY writer of either stage.

    `published=False` lays `.pending` BEFORE the result, so a result the drain
    can see always has attribution beside it; `published=True` promotes it to
    `.flag` after, and that is the only stage `residue` retires on. A promoted
    record is never demoted, so a late `pending` cannot reopen retired work.
    """
    require_recipient(recipient)
    if not _SENTINEL.match(task_id + PENDING_SUFFIX):
        raise ValueError(f"not a task id: {task_id!r}")
    done = done_flag(workspace, recipient, task_id)
    pend = pending_flag(workspace, recipient, task_id)
    if not published:
        if is_done_flag(done):
            return done
        _publish_record(pend)
        return pend
    _publish_record(done)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(pend)
    return done


def clear_pending(workspace, recipient: str, task_id: str) -> Path:
    """Withdraw a `.pending` hold this worker will not finish: the task went back to
    the live core, or its handler never ran. Retires this recipient's sentinel with
    it. Never touches `.flag` -- a finish is never undone -- and is idempotent, so a
    fallback that fires twice is harmless.
    """
    require_recipient(recipient)
    if not _SENTINEL.match(task_id + PENDING_SUFFIX):
        raise ValueError(f"not a task id: {task_id!r}")
    pend = pending_flag(workspace, recipient, task_id)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(pend)
    # The live core owns the payload now; a sentinel left here reads `completed`
    # once it publishes, and `sweep` retires only on a flag.
    if not is_done_flag(done_flag(workspace, recipient, task_id)):
        # Decide under the lock accept/release rename under; the flag check above is
        # not synchronized with mark_done, and a flag landing late only retires a finish.
        with arbitration(workspace, recipient) as dfd:
            _withdraw_locked(workspace, recipient, task_id, dfd)
    return pend


def _withdraw_locked(workspace, recipient: str, task_id: str, dfd: int) -> None:
    """Drop this recipient's hold on `task_id`: its `.pending` record and its sentinel.
    The caller holds the folder's `arbitration` (`dfd`)."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(pending_flag(workspace, recipient, task_id))
    name = find_in(dfd, task_id)
    if name is not None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=dfd)


# What a worker still owes: delivered and unanswered, accepted or not.
OWED_RESIDUE = ("pending", "died-mid-work")


def hand_off_to_core(workspace: Path, recipient: str) -> dict:
    """The owner's hand-off: every task `recipient` still owes goes back to the core.

    For each owed task the sentinel, the `.pending` record and the attribution are
    withdrawn together, so a replay no longer follows the committed delivery and the
    core's queue (tasks/ minus held work) counts it as unprocessed. A task with a
    ready result is never moved: that reply is delivered as the worker's and the core
    does not run it again. The caller must have retired the worker in the roster first
    (the fence `pool_router.deliver_one` re-checks) and confirmed its session gone.
    Returns {"handed_off": [...], "kept": {task_id: residue state}}.
    """
    ws = Path(workspace)
    require_recipient(recipient)
    out = {"handed_off": [], "kept": {}}
    # A pass that began before the fence can still land one sentinel; the lock-held
    # listing at the end of each pass is authoritative, so repeat until it is empty.
    while True:
        left = _hand_off_pass(ws, recipient, out)
        if not left:
            return out


def hand_off_own_inbox(workspace: Path, recipient: str, owed) -> dict:
    """The owner's hand-off for a worker on its own folders: each (task id, file) it still owes there
    (`pool_supervise.own_inbox_owed`) moves to the shared tasks/, attribution revoked once it has moved, and
    is touched so the core's watcher picks it up. A name the shared folder already holds is kept, never
    replaced. Returns {"handed_off": [...], "kept": {task_id: why}}."""
    import pool_attribution
    import undelivered_quarantine
    ws = Path(workspace)
    require_recipient(recipient)
    out = {"handed_off": [], "kept": {}}
    (ws / "tasks").mkdir(parents=True, exist_ok=True)
    for task_id, path in owed:
        dest = ws / "tasks" / f"{task_id}.txt"
        try:
            undelivered_quarantine.rename_noreplace(Path(path), dest)
        except FileExistsError as e:
            if undelivered_quarantine.no_primitive(e):
                raise
            out["kept"][task_id] = "shared-folder-holds-the-name"
            continue
        # Only a task that moved loses its owner record; a kept or failed one still needs it.
        pool_attribution.revoke(ws, task_id, recipient)
        with contextlib.suppress(FileNotFoundError):
            os.utime(dest)
        out["handed_off"].append(task_id)
    return out


def _owed_names(dfd: int) -> set:
    names = set()
    for name in os.listdir(dfd):
        got = parse_sentinel(name)
        if got is not None:
            names.add(got[0])
    return names


def _hand_off_pass(ws: Path, recipient: str, out: dict) -> set:
    """One locked pass; returns task ids sentinel'd here that this pass did not decide."""
    import pool_attribution
    import pool_router

    task_ids = sorted({parse_sentinel(p.name)[0] for p in accepted(ws, recipient) + pending(ws, recipient)
                       if is_regular_file(p)} - set(out["kept"]))
    # Same order as reconcile_interrupted: task locks, then the folder lock.
    with contextlib.ExitStack() as locks:
        for task_id in task_ids:
            locks.enter_context(pool_router.task_arbitration(ws, task_id))
        try:
            owners = {task_id: pool_router.committed_recipient(ws, task_id) for task_id in task_ids}
        except pool_router.RouterRefused as e:
            raise OSError(str(e)) from e
        with arbitration(ws, recipient) as dfd:
            for task_id in task_ids:
                state = _residue_state(ws, recipient, task_id, find_in(dfd, task_id))
                if owners[task_id] != recipient or state not in OWED_RESIDUE:
                    out["kept"][task_id] = state if owners[task_id] == recipient else "not-owned"
                    continue
                _withdraw_locked(ws, recipient, task_id, dfd)
                pool_attribution.revoke(ws, task_id, recipient)
                out["handed_off"].append(task_id)
            return _owed_names(dfd) - set(out["kept"]) - set(task_ids)


@contextlib.contextmanager
def wake_switch_lock(workspace, recipient: str):
    """A target-only wake and a folder switch for the same seat never interleave: each runs whole under this.
    Lock order: this -> task (pool_router) -> deliveries folder -> worker switch (connections) -> record."""
    from file_lock import locked_file
    require_recipient(recipient)
    with locked_file(_root(workspace) / "state" / "locks" / f"worker-wake-{recipient}.lock", create_mode=0o600):
        yield


def migrate_to_own_dirs(workspace, recipient: str, own_tasks, own_origin) -> dict:
    """Under `wake_switch_lock`, so a wake in flight finishes first and is seen published: `_migrate_locked`."""
    with wake_switch_lock(workspace, recipient):
        return _migrate_locked(workspace, recipient, own_tasks, own_origin)


def _migrate_locked(workspace, recipient: str, own_tasks, own_origin) -> dict:
    """Empty `recipient`'s deliveries folder into its own tasks folder, for a worker switched to its own
    folders. Under each task's lock and the folder lock: a task its own lane queued (`own_origin(id)`), or one
    marked for it alone (`target_only_for`), has its payload moved into `own_tasks` and its sentinel archived. Any other task still `pending` (never
    accepted) is handed back as `hand_off_to_core` does: attribution revoked first, then sentinel and `.pending`
    record withdrawn, payload touched so the core's watcher picks it up. One the worker accepted, or answered,
    stays the worker's: its session may still be running it, so only a hand-off after that session is gone
    (`pool_manage.py retire --hand-off`) gives it to the core. While any task the worker accepted is still
    unanswered (`died-mid-work`, its own lane's included) nothing moves at all, so the switch waits and that
    work stays where supervision reads it. Idempotent: an interrupted pass leaves the sentinel, so a re-run
    revisits the task. Returns {"moved", "returned", "kept": {id: why}, "owed": [ids accepted, unanswered]}.
    Refused (ValueError) once the worker's retirement has begun (`connections.worker_retiring`)."""
    import connections
    import pool_attribution
    import pool_router
    import undelivered_quarantine

    ws, own_tasks = Path(workspace), Path(own_tasks)
    require_recipient(recipient)
    out = {"moved": [], "returned": [], "kept": {}, "owed": []}
    task_ids = sorted({parse_sentinel(p.name)[0] for p in accepted(ws, recipient) + pending(ws, recipient)
                       if is_regular_file(p)})
    with contextlib.ExitStack() as locks:
        for task_id in task_ids:
            locks.enter_context(pool_router.task_arbitration(ws, task_id))
        with arbitration(ws, recipient) as dfd:
            locks.enter_context(connections.worker_switch_lock(recipient, ws))
            if connections.worker_retiring(recipient, ws):
                raise ValueError(f"worker {recipient} is being retired: nothing was moved")
            out["owed"] = [t for t in task_ids if find_in(dfd, t) is not None
                           and _residue_state(ws, recipient, t, find_in(dfd, t)) == "died-mid-work"]
            if out["owed"]:
                out["kept"] = {t: "accepted" for t in out["owed"]}
                return out
            for task_id in task_ids:
                if find_in(dfd, task_id) is None:
                    continue
                payload = payload_path(ws, task_id)
                # A target-only task moves with its seat: handed back, the core would take it.
                if not (own_origin(task_id) or target_only_for(payload, recipient)):
                    state = _residue_state(ws, recipient, task_id, find_in(dfd, task_id))
                    if state != "pending":
                        out["kept"][task_id] = "accepted" if state == "died-mid-work" else state
                        continue
                    # Attribution first: a sentinel left by an interruption makes the next pass revisit.
                    pool_attribution.revoke(ws, task_id, recipient)
                    _withdraw_locked(ws, recipient, task_id, dfd)
                    with contextlib.suppress(FileNotFoundError):
                        os.utime(payload)
                    out["returned"].append(task_id)
                    continue
                if is_regular_file(payload):
                    own_tasks.mkdir(parents=True, exist_ok=True)
                    try:
                        undelivered_quarantine.rename_noreplace(payload, own_tasks / payload.name)
                    except FileExistsError as e:
                        if undelivered_quarantine.no_primitive(e):
                            raise  # nothing moved: the run fails and a re-run retries
                        out["kept"][task_id] = "own-folder-holds-the-name"
                        continue
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(pending_flag(ws, recipient, task_id))
                afd = _open_archive(dfd)
                try:
                    for name in sentinel_names(task_id):
                        if regular_file_state(name, dir_fd=dfd) == "regular":
                            _move_into_archive(dfd, afd, name)
                finally:
                    os.close(afd)
                out["moved"].append(task_id)
    return out


# A task carrying `target_only: <recipient>` above `task:` is for that recipient alone (pool_ask).
TARGET_ONLY_HEADER = "target_only"


def target_only_for(payload, recipient: str) -> bool:
    """Whether the task at `payload` is marked for `recipient` alone; only headers above `task:` count."""
    try:
        with open(payload, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("task:"):
                    return False
                key, sep, value = line.partition(":")
                if sep and key.strip() == TARGET_ONLY_HEADER:
                    return value.strip() == recipient
    except OSError:
        return False
    return False


def writer_path() -> Path:
    """The executable a spawner injects as SUTANDO_POOL_DELIVERY_SCRIPT: this file,
    absolute. The core never locates it (docs/architecture-boundaries.md); the
    skill hands it over, and the launcher forwards it into the worker session.
    """
    return Path(__file__).resolve()


def pending(workspace: Path, recipient: str) -> list[Path]:
    """Pending sentinels in this recipient's folder, oldest first.

    Ordering is by the sentinel's own mtime, so a reader drains in delivery
    order without reading any payload.
    """
    d = deliveries_dir(workspace, recipient)
    if not d.is_dir():
        return []
    out = []
    for p in d.iterdir():
        got = parse_sentinel(p.name)
        if got and not got[1]:
            # Unlocked listing: a sentinel withdrawn since is no longer pending. Only ENOENT says so.
            try:
                out.append((p.stat().st_mtime, p.name, p))
            except FileNotFoundError:
                continue
    return [p for _mtime, _name, p in sorted(out, key=lambda t: t[:2])]


def accepted(workspace: Path, recipient: str) -> list[Path]:
    d = deliveries_dir(workspace, recipient)
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir()
                  if (got := parse_sentinel(p.name)) and got[1])


def regular_file_state(path, dir_fd=None) -> str:
    """"regular", "absent" (ENOENT/ENOTDIR), "non-regular" (a directory, a
    symlink or a FIFO at the name) or "unknown" (any other OSError: EACCES, EIO).
    Only the first three are verdicts about the path; "unknown" is about this call.
    O_NONBLOCK: a FIFO at the name would otherwise block the open with no writer.
    With `dir_fd`, `path` is a name resolved against that open directory."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError as e:
        return "non-regular" if e.errno == errno.ELOOP else "unknown"
    try:
        return "regular" if stat.S_ISREG(os.fstat(fd).st_mode) else "non-regular"
    finally:
        os.close(fd)


def is_regular_file(path) -> bool:
    """A REGULAR file at that exact name, never followed. `exists()` accepts a
    directory or a symlink, and authorising delivery on one lets a planted link
    decide which body the caller reads. Fail-closed: an unopenable path is False.
    """
    return regular_file_state(path) == "regular"


def sentinel_names(task_id: str) -> tuple[str, str, str]:
    return (task_id + PENDING_SUFFIX, task_id + ACCEPTED_SUFFIX, task_id + LEGACY_ACCEPTED_SUFFIX)


def find(workspace: Path, recipient: str, task_id: str) -> Path | None:
    """The sentinel for `task_id` under either name, or None."""
    d = deliveries_dir(workspace, recipient)
    for name in sentinel_names(task_id):
        p = d / name
        if is_regular_file(p):
            return p
    return None


def find_in(dir_fd: int, task_id: str) -> str | None:
    """`find`, anchored: the sentinel NAME under an open recipient directory, or None."""
    for name in sentinel_names(task_id):
        if regular_file_state(name, dir_fd=dir_fd) == "regular":
            return name
    return None


def parse_entry(entry, workspace=None) -> tuple[Path, str, str, bool]:
    """The (workspace, recipient, task_id, accepted) a delivery entry path names.

    Inverse of `deliveries_dir` plus the sentinel grammar, and the only reader in
    that direction: a second inverse drifts the first time the layout moves.

    Raises NotDelivered unless the path is shaped the way this module writes one
    AND a sentinel for that task is present — a name on its own is not delivered.
    """
    p = Path(entry)
    got = parse_sentinel(p.name)
    if got is None:
        raise NotDelivered(f"not a delivery sentinel: {entry!r}")
    task_id, was_accepted = got
    folder = p.parent
    recipient = folder.name
    if not RECIPIENT.match(recipient):
        raise NotDelivered(f"not a recipient id: {recipient!r}")
    ws = Path(workspace) if workspace is not None else folder.parent.parent
    # Against the forward builder rather than a literal layout, so the two
    # directions cannot disagree about where a recipient's deliveries live.
    if deliveries_dir(ws, recipient).resolve() != folder.resolve():
        raise NotDelivered(f"not inside this workspace's deliveries: {entry!r}")
    if find(ws, recipient, task_id) is None:
        raise NotDelivered(f"no delivery for {task_id} under {folder}")
    return ws, recipient, task_id, was_accepted


@contextlib.contextmanager
def arbitration(workspace, recipient: str, _between_validation_and_open=None, _after_lock=None):
    """One lock per folder around publish, accept and release, so a check of
    both names and the rename that follows it cannot interleave.

    Anchored: the recipient directory is opened with O_DIRECTORY|O_NOFOLLOW,
    `.lock` is opened and flocked relative to that fd, and the fd is yielded so
    the protected body reads and mutates relative to it. A folder swapped for a
    symlink at any point cannot gain the lock nor redirect the body: the check
    and the open are one, and the body never resolves the path again.
    The two `_` arguments are test seams for the swap windows."""
    d = deliveries_dir(workspace, recipient)
    if d.is_symlink():
        raise OSError(errno.ELOOP, "recipient directory is a symlink alias", str(d))
    d.mkdir(parents=True, exist_ok=True)
    if _between_validation_and_open:
        _between_validation_and_open()
    dfd = os.open(str(d), os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        lfd = os.open(LOCK_NAME, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o644, dir_fd=dfd)
        try:
            if not stat.S_ISREG(os.fstat(lfd).st_mode):
                raise OSError(errno.EINVAL, "lock entry is not a regular file", LOCK_NAME)
            fcntl.flock(lfd, fcntl.LOCK_EX)
            if _after_lock:
                _after_lock()
            yield dfd
        finally:
            os.close(lfd)
    finally:
        os.close(dfd)


def accept(sentinel: Path) -> Path:
    """Take a pending delivery: rename it to the accepted name, under the folder lock."""
    got = parse_sentinel(sentinel.name)
    if got is None or got[1]:
        raise NotDelivered(f"not a pending sentinel: {sentinel.name}")
    dst = sentinel.with_name(got[0] + ACCEPTED_SUFFIX)
    with arbitration(sentinel.parent.parent.parent, sentinel.parent.name) as dfd:
        # A stray pending name beside the accepted one: rename would silently
        # replace work in flight. (A racing loser's source is gone: OSError.)
        if regular_file_state(dst.name, dir_fd=dfd) == "regular" and regular_file_state(sentinel.name, dir_fd=dfd) == "regular":
            raise NotDelivered(f"already accepted: {dst.name}")
        os.rename(sentinel.name, dst.name, src_dir_fd=dfd, dst_dir_fd=dfd)
    return dst


def release(sentinel: Path) -> Path:
    """Hand an accepted delivery back to the SAME recipient for its next run."""
    got = parse_sentinel(sentinel.name)
    if got is None or not got[1]:
        raise NotDelivered(f"not an accepted sentinel: {sentinel.name}")
    dst = sentinel.with_name(got[0] + PENDING_SUFFIX)
    with arbitration(sentinel.parent.parent.parent, sentinel.parent.name) as dfd:
        os.rename(sentinel.name, dst.name, src_dir_fd=dfd, dst_dir_fd=dfd)
    return dst


def reconcile_interrupted(workspace: Path, recipient: str) -> list[str]:
    """Re-offer unfinished accepted work to its owner after confirmed session absence."""
    import pool_router

    ws = Path(workspace)
    released = []
    task_ids = sorted({parse_sentinel(p.name)[0] for p in accepted(ws, recipient)
                       if is_regular_file(p)})
    # Keep router assignments stable through the transition: task locks precede
    # folder locks, and holders must finish before this folder is locked.
    with contextlib.ExitStack() as locks:
        for task_id in task_ids:
            locks.enter_context(pool_router.task_arbitration(ws, task_id))
        try:
            owners = {task_id: pool_router.committed_recipient(ws, task_id)
                      for task_id in task_ids}
        except pool_router.RouterRefused as e:
            raise OSError(str(e)) from e
        with arbitration(ws, recipient) as dfd:
            for task_id in task_ids:
                if owners[task_id] != recipient:
                    continue
                name = find_in(dfd, task_id)
                if _residue_state(ws, recipient, task_id, name) != "died-mid-work":
                    continue
                try:
                    os.rename(name, task_id + PENDING_SUFFIX, src_dir_fd=dfd, dst_dir_fd=dfd)
                except FileNotFoundError:
                    continue
                released.append(task_id)
    return released


def classify_residue(has_flag: bool, has_result: bool, sentinel_name: Optional[str],
                     payload: bool, archived: bool) -> str:
    """Pure delivery classification shared by boot sweeps and dead-session recovery."""
    # The flag is terminal on its own: the bridge drains the result file on
    # delivery, so after a drain the flag is the only durable evidence left.
    if has_flag:
        return "finished"
    if has_result:
        return "completed"
    if sentinel_name is None:
        if payload and not archived:
            return "undelivered"
        return "clean"
    if not payload:
        return "stale-sentinel"
    return "died-mid-work" if parse_sentinel(sentinel_name)[1] else "pending"


def _residue_state(ws: Path, recipient: str, task_id: str, sentinel_name: Optional[str]) -> str:
    return classify_residue(
        is_done_flag(done_flag(ws, recipient, task_id)),
        find_ready_result(results_dir(ws), task_id) is not None,
        sentinel_name, payload_path(ws, task_id).is_file(),
        archived_payload(ws, task_id).is_file())


def residue(workspace: Path, recipient: str, task_id: str) -> str:
    """What a crash left behind, read without a journal.

    One name per state, each mapped by `sweep` to exactly one action.
    """
    ws = Path(workspace)
    sentinel = find(ws, recipient, task_id)
    return _residue_state(ws, recipient, task_id, sentinel.name if sentinel else None)


def prune_spent(workspace: Path, recipient: str) -> dict:
    """Retire `recipient`'s spent sentinels and nothing else: no release, no re-offer,
    and nothing deleted. `archive_finished` moves every sentinel `sentinel_retirable`
    allows into `archive/`, and `prune_archive` drops archived files older than
    ARCHIVE_MAX_AGE_DAYS; both are fail-open (an OSError lands in `archive_error` /
    `prune_error`). Every sentinel still in the inbox afterwards is `kept`, a move that
    could not happen included. Safe beside a live watcher, which `sweep` is not.
    """
    ws = Path(workspace)
    actions = {"archived": [], "pruned": [], "kept": []}
    ids = sorted({parse_sentinel(p.name)[0] for p in accepted(ws, recipient) + pending(ws, recipient)})
    try:
        archive_finished(ws, recipient, task_ids=ids, moved=actions["archived"])
    except OSError as e:
        actions["archive_error"] = f"{type(e).__name__}: {e}"
    try:
        actions["pruned"] = prune_archive(ws, recipient)
    except OSError as e:
        actions["prune_error"] = f"{type(e).__name__}: {e}"
    actions["kept"] = sorted({parse_sentinel(p.name)[0] for p in accepted(ws, recipient) + pending(ws, recipient)})
    return actions


def archive_finished(workspace, recipient: str, *, dry_run: bool = False,
                     task_ids=None, moved: Optional[list] = None,
                     deadline: Optional[float] = None) -> dict:
    """Move every sentinel `sentinel_retirable` allows into `archive/`; open tasks keep theirs.
    `task_ids` narrows the pass to those tasks (prune_spent, the boot sweep, the supervisor's
    retire). Without it a missing task's sentinel stays: the inbox resolver still judges those.

    The folder is scanned without its lock; each move then takes the lock the router delivers
    under, re-checks that one task and moves it, so a task re-queued meanwhile keeps its hold and
    a route waits on one entry, never the scan. Moved, never deleted: a move that cannot happen
    leaves the sentinel where it is; `prune_spent` later deletes aged archived files through
    `prune_archive`. `deadline` (time.monotonic) stops the pass between entries; the ids it did not
    decide are counted in "deferred" and the next pass picks them up. Returns {"archived": [task
    ids], "kept": {disposition: count}, "sentinels": n, "deferred": n}. A caller's `moved` list
    gets each id as it moves, so a raise mid-loop keeps them.
    """
    import task_disposition as tdisp

    ws = Path(workspace)
    d = deliveries_dir(ws, recipient)
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        names = []
    by_id: dict[str, list[str]] = {}
    for name in names:
        got = parse_sentinel(name)
        if got is not None and is_regular_file(d / name):
            by_id.setdefault(got[0], []).append(name)
    if task_ids is not None:
        wanted = set(task_ids)
        by_id = {t: v for t, v in by_id.items() if t in wanted}
    ids = sorted(by_id)
    disp: dict = {}
    scanned = 0
    while scanned < len(ids) and not _past(deadline):
        chunk = ids[scanned:scanned + _DISPOSITION_CHUNK]
        disp.update(tdisp.task_dispositions(ws, chunk))
        scanned += len(chunk)
    decided = ids[:scanned]
    finished = [t for t in decided if t in disp and _retirable_given(ws, recipient, t, disp[t])
                and (task_ids is not None or disp[t] != tdisp.MISSING)]
    kept: dict[str, int] = {}
    for t in set(decided) - set(finished):
        state = disp.get(t, "unreadable-id")
        if state in tdisp.SETTLED:
            state += "-payload-live"
        kept[state] = kept.get(state, 0) + 1
    out = {"archived": [] if moved is None else moved, "kept": kept,
           "sentinels": sum(len(v) for v in by_id.values()), "deferred": len(ids) - scanned}
    if dry_run:
        out["archived"] = finished
        return out
    for i, t in enumerate(finished):
        if _past(deadline):
            out["deferred"] += len(finished) - i
            break
        with arbitration(ws, recipient) as dfd:
            if not sentinel_retirable(ws, recipient, t):  # the same rule, under the lock
                kept["re-queued"] = kept.get("re-queued", 0) + 1
                continue
            afd = _open_archive(dfd)
            try:
                for name in sentinel_names(t):
                    if regular_file_state(name, dir_fd=dfd) == "regular":
                        _move_into_archive(dfd, afd, name)
            finally:
                os.close(afd)
        out["archived"].append(t)
    return out


# Ids per bulk disposition lookup when a pass has a deadline: small enough to stop near it.
_DISPOSITION_CHUNK = 64


def _past(deadline: Optional[float]) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _open_archive(dfd: int) -> int:
    """The recipient's `archive/`, created if absent and opened without following a link."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(ARCHIVE_DIR, 0o755, dir_fd=dfd)
    return os.open(ARCHIVE_DIR, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dfd)


def prune_archive(workspace, recipient: str, *, max_age_days: float = ARCHIVE_MAX_AGE_DAYS,
                  now: Optional[float] = None) -> list[str]:
    """Remove regular files at the top of `recipient`'s `archive/` older than `max_age_days`.

    Nothing is followed: the folder and `archive/` are opened O_NOFOLLOW, and a symlink,
    a directory or anything not regular inside is left alone. A per-file OSError skips
    that file; one opening the folder or `archive/` propagates (absent means nothing to do).
    Returns the names removed.
    """
    cutoff = (time.time() if now is None else now) - max_age_days * 86400
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        dfd = os.open(str(deliveries_dir(workspace, recipient)), flags)
    except FileNotFoundError:
        return []
    try:
        try:
            afd = os.open(ARCHIVE_DIR, flags, dir_fd=dfd)
        except FileNotFoundError:
            return []
    finally:
        os.close(dfd)
    removed = []
    try:
        for name in sorted(os.listdir(afd)):
            try:
                st = os.stat(name, dir_fd=afd, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                    os.unlink(name, dir_fd=afd)
                    removed.append(name)
            except OSError:
                continue
    finally:
        os.close(afd)
    return removed


def _move_into_archive(dfd: int, afd: int, name: str) -> None:
    # link() refuses an existing name where rename() would replace an earlier record.
    dst, n = name, 0
    while True:
        try:
            os.link(name, dst, src_dir_fd=dfd, dst_dir_fd=afd)
            break
        except FileExistsError:
            n += 1
            dst = f"{name}.{n}"
    os.unlink(name, dir_fd=dfd)


def sentinel_retirable(workspace, recipient: str, task_id: str) -> bool:
    """May this sentinel leave the inbox? The one rule (`_retirable_given`) for one id; a
    malformed id never leaves."""
    try:
        d = task_disposition(Path(workspace), task_id)
    except ValueError:
        return False
    return _retirable_given(Path(workspace), recipient, task_id, d)


def _retirable_given(ws: Path, recipient: str, task_id: str, disposition: str) -> bool:
    """Its task is archived or gone, or answered with its payload out of tasks/ or this
    recipient's done flag written: until then the bridge still reads whose reply it is."""
    from task_archive import find_task_file
    if disposition == ANSWERED:
        return (find_task_file(ws / "tasks", task_id) is None
                or _flagged_answer(ws, recipient, task_id, disposition))
    return disposition in (ARCHIVED, MISSING)


def _flagged_answer(ws: Path, recipient: str, task_id: str, disposition: str) -> bool:
    return disposition == ANSWERED and is_done_flag(done_flag(ws, recipient, task_id))


def sweep(workspace: Path, recipient: str) -> dict:
    """Boot reconciliation. An event that fired while nobody listened is gone,
    so a reader that only streams never learns about it."""
    ws = Path(workspace)
    seen = set()
    actions = {"ready": [], "released": [], "completed": [], "retired": [], "stale": [], "kept": []}
    for p in accepted(ws, recipient) + pending(ws, recipient):
        task_id = parse_sentinel(p.name)[0]
        if task_id in seen:
            continue
        seen.add(task_id)
        state = residue(ws, recipient, task_id)
        if state in ("finished", "stale-sentinel") and not sentinel_retirable(ws, recipient, task_id):
            # residue reads only the bare payload and the flag; a task still live in
            # tasks/ (a lane's claim too) with no result would go back to the core's queue.
            actions["kept"].append(task_id)
        elif state == "pending":
            actions["ready"].append(task_id)
        elif state == "died-mid-work":
            release(p)
            actions["released"].append(task_id)
        elif state == "completed":
            actions["completed"].append(task_id)
        elif state == "finished":
            # The flag says done and the task is spent. Leaving the sentinel
            # would hand finished work back as ready on the next boot.
            actions["retired" if _archive_one(ws, recipient, task_id) else "kept"].append(task_id)
        elif state == "stale-sentinel":
            actions["stale" if _archive_one(ws, recipient, task_id) else "kept"].append(task_id)
        else:
            raise AssertionError(f"unmapped residue state {state!r} for {task_id}")
    return actions


def _archive_one(ws: Path, recipient: str, task_id: str) -> bool:
    """archive_finished for one task; an unusable archive/ moves nothing and the sentinel stays."""
    try:
        return task_id in archive_finished(ws, recipient, task_ids=[task_id])["archived"]
    except OSError:
        return False


def read_payload(workspace: Path, task_id: str) -> str | None:
    """The task text from `tasks/`, which a sentinel only points at.

    The bridges write header-format text, never JSON; a reader that wants
    fields parses it with local_task_protocol, not here.
    """
    p = payload_path(Path(workspace), task_id)
    if not p.is_file():
        return None
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _emit(task_id: str) -> None:
    # A dead consumer must end the reader rather than let events pile up unseen.
    try:
        print(f"DELIVERY: {task_id}", flush=True)
    except BrokenPipeError:
        raise SystemExit(0)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="read one recipient's delivery folder")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--recipient", default="core")
    ap.add_argument("command", choices=("sweep", "pending", "watch", "prune-spent", "residue",
                                       "payload", "mark-done", "writer-path", "archive-finished"))
    ap.add_argument("worker", nargs="?", help="for `archive-finished`: the recipient (or --recipient)")
    ap.add_argument("--dry-run", action="store_true",
                    help="for `archive-finished`: print the counts, move nothing")
    ap.add_argument("--task-id")
    ap.add_argument("--sentinel")
    ap.add_argument("--stage", choices=("pending", "done", "abandon"),
                    help="for `mark-done`: pending = before the result, done = after, "
                         "abandon = withdraw a pending hold (never a finish)")
    ap.add_argument("--interval", type=float, default=1.0)
    a = ap.parse_args(argv)
    ws = Path(a.workspace)

    if a.command == "payload":
        # A sentinel names its payload and holds none; the mapping lives here
        # so a caller never re-spells tasks/.
        if not a.sentinel:
            ap.error("--sentinel is required for payload")
        parsed = parse_sentinel(a.sentinel)
        if parsed is None:
            ap.error(f"not a delivery sentinel: {a.sentinel}")
        print(payload_path(ws, parsed[0]))
    if a.command == "writer-path":
        print(writer_path())
        return 0
    if a.command == "mark-done":
        if not a.task_id or not a.stage:
            ap.error("--task-id and --stage are required for mark-done")
        if a.stage == "abandon":
            print(clear_pending(ws, a.recipient, a.task_id))
            return 0
        print(mark_done(ws, a.recipient, a.task_id, published=a.stage == "done"))
        return 0
    if a.command == "residue":
        if not a.task_id:
            ap.error("--task-id is required for residue")
        print(residue(ws, a.recipient, a.task_id))
        return 0
    if a.command == "pending":
        for p in pending(ws, a.recipient):
            print(parse_sentinel(p.name)[0])
        return 0
    if a.command == "sweep":
        print(json.dumps(sweep(ws, a.recipient), indent=2))
        return 0
    if a.command == "prune-spent":
        print(json.dumps(prune_spent(ws, a.recipient), indent=2))
        return 0
    if a.command == "archive-finished":
        recipient = a.worker or a.recipient
        got = archive_finished(ws, recipient, dry_run=a.dry_run)
        print(json.dumps({"recipient": recipient, "dry_run": a.dry_run, "sentinels": got["sentinels"],
                          "archive" if a.dry_run else "archived": len(got["archived"]),
                          "keep": got["kept"]}, indent=2, sort_keys=True))
        return 0

    # A release puts the name back as pending, and pending-at-boot is exactly
    # what a streaming reader never hears about: announce both.
    boot = sweep(ws, a.recipient)
    for task_id in boot["ready"] + boot["released"]:
        _emit(task_id)
    announced = {parse_sentinel(p.name)[0] for p in pending(ws, a.recipient)}
    while True:
        time.sleep(a.interval)
        now = {parse_sentinel(p.name)[0] for p in pending(ws, a.recipient)}
        for task_id in sorted(now - announced):
            _emit(task_id)
        announced = now


if __name__ == "__main__":
    sys.exit(main())
