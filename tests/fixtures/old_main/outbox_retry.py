"""How the release before `tried_time` reads and writes an item's retry record: these three functions verbatim from its
src/outbox.py, over today's file helpers. For going back a release with records the new one wrote."""
from __future__ import annotations

import math
from pathlib import Path

from ag2_sparrow.outbox import RetrySchedule, _read_item, _write_item, park_item


def _retry_exhausted(retry: dict, now: float) -> bool:
    return now >= retry["deadline"] and retry["failures"] >= retry.get("min_attempts", 5)


def retry_ready_locked(root: Path, item_id: str, schedule: RetrySchedule,
                       now: float) -> bool:
    """Called under the item lock, before acquiring a delivery claim."""
    d = _read_item(root, item_id)
    retry = d.get("retry")
    if retry is None:
        retry = {"started_at": now, "deadline": now + schedule.window_s,
                 "next_attempt_at": now, "failures": 0, "min_attempts": schedule.min_attempts,
                 "initial_delay_s": schedule.initial_delay_s,
                 "max_delay_s": schedule.max_delay_s}
        d["retry"] = retry
        _write_item(root, item_id, d)
    try:
        valid = (isinstance(retry, dict)
                 and all(math.isfinite(retry[k]) for k in (
                     "started_at", "deadline", "next_attempt_at", "initial_delay_s", "max_delay_s"))
                 and retry["started_at"] <= retry["next_attempt_at"]
                 and retry["started_at"] < retry["deadline"]
                 and 0 < retry["initial_delay_s"] <= retry["max_delay_s"]
                 and isinstance(retry["failures"], int) and retry["failures"] >= 0
                 and isinstance(retry.get("min_attempts", 5), int)
                 and not isinstance(retry.get("min_attempts", 5), bool)
                 and retry.get("min_attempts", 5) >= 1)
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        park_item(root, item_id, "invalid-retry-state")
        return False
    if _retry_exhausted(retry, now):
        park_item(root, item_id, "retry-window-exhausted")
        return False
    return now >= retry["next_attempt_at"]


def retry_failed_locked(root: Path, item_id: str, now: float) -> None:
    """Persist failure accounting and the next eligible time under the claim lock."""
    d = _read_item(root, item_id)
    retry = d["retry"]
    retry["failures"] += 1
    delay = min(retry["max_delay_s"],
                retry["initial_delay_s"] * 2 ** min(retry["failures"] - 1, 30))
    retry["next_attempt_at"] = (min(now + delay, retry["deadline"])
                                if now < retry["deadline"] else now + delay)
    d["attempts"] = int(d.get("attempts", 0)) + 1
    d.pop("dispatching", None)  # a definite refusal: nothing is in doubt, in this same write
    if _retry_exhausted(retry, now):
        d.update(status="PARKED", reason="retry-window-exhausted")
    _write_item(root, item_id, d)
