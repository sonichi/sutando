"""What became of the answers this agent gave, read from the outbox itself.

A task file and a result file come and go: a result stays while its delivery is retried, and a refused one is moved
aside with its task archived. The outbox record outlives both, so health reads it, never the files' presence. What is there and cannot be read is unknown, and unknown is reported,
never taken for nothing."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import NamedTuple

from ... import gateway_instance, local_task_protocol, outbox, task_attempts
from ...delivery_core import is_really_delivered
from ...proactive_routing import PROACTIVE_OUTBOX_DIRNAME

ENDED = ("DELIVERED", "PARKED")


def listing(folder: Path, prefix: str = "", suffix: str = "") -> "tuple[list[tuple[Path, float]], bool]":
    """([(entry, when it last changed)], whether anything there could not be read). A folder or an entry that is
    not there is nothing; one that is there and cannot be read is never taken for nothing."""
    found, unreadable = [], False
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith(prefix) and entry.name.endswith(suffix):
                    try:
                        found.append((Path(entry.path), entry.stat().st_mtime))
                    except FileNotFoundError:
                        continue
                    except OSError:
                        unreadable = True
    except FileNotFoundError:
        pass
    except OSError:
        unreadable = True
    return sorted(found), unreadable


def _records(result_dir: Path) -> "tuple[list[tuple[dict, float]], bool]":
    """([(record, when it last changed)] of every answer in every instance's outbox, whether any part could not be
    read). A record that is no record is PARKED; the proactive outbox holds room lines and the files' one uploads, not answers."""
    roots, unreadable = listing(result_dir, ".outbox")
    found = []
    for root, _at in roots:
        if (root.name == PROACTIVE_OUTBOX_DIRNAME or root.name.startswith(outbox.RESULT_FILES_ROOT)
                or not root.is_dir()):
            continue
        items, unread = listing(outbox._items_dir(root), suffix=".json")
        unreadable |= unread
        for path, at in items:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except OSError:
                unreadable = True
                continue
            except (ValueError, RecursionError):
                record = None
            found.append((record if isinstance(record, dict) else {"status": "PARKED"}, at))
    return found, unreadable


class Undelivered(NamedTuple):
    """Each time is since when the oldest such answer made no progress, or None. `waiting`: still to be sent, or its
    attempt cannot be told. `unproven`: given up, with no answer really delivered after it. `parked`: given up,
    whatever came after. `unreadable`: some answer or record is there and cannot be read."""
    waiting: "float | None"
    unproven: "float | None"
    parked: "float | None"
    unreadable: bool


def undelivered(result_dir: Path, state_dir: Path) -> Undelivered:
    records, unreadable = _records(result_dir)
    results, unread = listing(result_dir, "task-", ".txt")
    waiting = [at for record, at in records if record.get("status") not in ENDED]
    # An answer on disk that no outbox record accounts for: nothing sent it, or the ledger cannot say which would be.
    waiting += [at for path, at in results if not recorded(result_dir, path.stem, state_dir)]
    last = max((at for record, at in records if is_really_delivered(record)), default=None)
    parked = [at for record, at in records if record.get("status") == "PARKED"]
    unproven = [at for at in parked if last is None or last <= at]
    return Undelivered(min(waiting, default=None), min(unproven, default=None), min(parked, default=None),
                       unreadable or unread)


def _current(result_dir: Path, tid: str, state_dir: Path) -> "tuple[Path, str | None, object]":
    """(outbox, item, ledger entry) of the attempt now current for `tid`; no item when that cannot be told."""
    instance = tid[len("task-"):].split("~", 1)[0] if "~" in tid else ""
    root = gateway_instance.outbox_root(result_dir, instance)
    if not gateway_instance.owns(tid, instance):
        return root, None, None
    item = gateway_instance.broker_tid(tid, instance)
    if not local_task_protocol.valid_task_id(item):
        return root, None, None
    ledger = task_attempts.TaskAttempts(state_dir, suffix=gateway_instance.suffix(instance))
    run, entry = ledger.run_item(tid), ledger.entry(item)
    if run is task_attempts.UNKNOWN or entry is task_attempts.UNKNOWN:
        return root, None, None
    return root, run or item, entry


def recorded(result_dir: Path, tid: str, state_dir: Path) -> bool:
    """The outbox has an answer of the attempt now current for `tid`, whatever became of it. False when the ledger or
    the record cannot be read, so the task or its answer still counts as waiting."""
    root, item, _entry = _current(result_dir, tid, state_dir)
    return item is not None and outbox.item_status(root, item) is not None


def really_answered(result_dir: Path, tid: str, state_dir: Path) -> bool:
    """The current attempt of `tid` was answered and the broker took the answer. False for an answer it settled by
    refusing, one of an attempt since replaced, and whenever the ledger or the record cannot be read."""
    root, item, entry = _current(result_dir, tid, state_dir)
    try:
        record = outbox.read_item(root, item) if item is not None else None
    except (OSError, ValueError):
        return False
    if not is_really_delivered(record):
        return False
    if not isinstance(entry, dict):
        return True  # the attempt is over; its record is the last word
    sent = record.get("lifecycle")
    return isinstance(sent, dict) and all(sent.get(k) == entry.get(k)
                                          for k in ("run", "execution_generation", "wake_episode"))
