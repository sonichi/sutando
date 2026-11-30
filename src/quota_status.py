#!/usr/bin/env python3
"""The core's (or a pool worker's) Claude quota as a room-visible status (`quota_status.v1`): one projection, one debounce.

`project()` turns the quota record (`state/quota-state.json`) into the small block the gateway
bridge sends as `health.quota` on its heartbeat, for the s.space agent sidebar. `read()` projects
only a record of the core's own login, by the rule the recovery record and the limit hold use
(`quota_availability.record_for_account`, which holds a status line record to `trusted_record`
and a proxy record to its `acct_` label). With `worker`, it projects instead the record of the
account that pool worker's seat was launched on (`core_limit_hold.running_account`): the top level
when it is that login's, else its entry under `accounts`; an unknown account has no block.
The block carries only the 5-hour and 7-day used percentages and reset times, the limit state, when a limit resumes, and when the
record was last checked. Never the account digest, the `accounts` map, headers, the rejection
ledger, the model or anything else in the record.

`Debounced` holds the block steady between meaningful changes, so the heartbeat's own
change check beats early only when a percentage moved by at least one point or the limit state
flipped; otherwise the held block is refreshed at most every five minutes.

    quota_status.py show     the block as it would be sent now (read-only)

The literal wire example is `contracts/quota_status.v1/heartbeat.json`.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_availability as qa
from workspace_default import resolve_workspace, status_read_path

CAPABILITY = "quota_status.v1"
VERSION = 1
LIMIT_STATES = ("allowed", "overage", "rejected")
WINDOWS = (("five_hour", "5h"), ("seven_day", "7d"))
MIN_POINTS = 1.0
MAX_HOLD_S = 300.0


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _epoch(value: Any) -> Optional[int]:
    n = _num(value)
    if n is not None:
        return int(n)
    at = qa._parse_when(value)
    return int(at) if at is not None else None


def _num_str(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _window(record: dict, short: str) -> Optional[dict]:
    headers = record.get("headers") if isinstance(record.get("headers"), dict) else {}
    frac = _num(record.get(f"utilization_{short}"))
    if frac is None:
        try:
            frac = float(headers.get(f"anthropic-ratelimit-unified-{short}-utilization"))
        except (TypeError, ValueError):
            return None
    reset = _epoch(record.get(f"resets_at_{short}"))
    if reset is None:
        reset = _epoch(_num_str(headers.get(f"anthropic-ratelimit-unified-{short}-reset")))
    return {"used_pct": round(frac * 100.0, 1), "resets_at": reset}


def _limit_state(record: dict) -> str:
    state = record.get("limit_state")
    return state if state in LIMIT_STATES else qa.classify_limit_state(record)


def _resumes_at(record: dict, windows: dict, now: float) -> Optional[int]:
    until = _epoch(record.get("rejected_until"))
    if until is not None and until > now:
        return until
    ahead = [(w["used_pct"], w["resets_at"]) for w in windows.values()
             if w.get("resets_at") is not None and w["resets_at"] > now]
    return max(ahead)[1] if ahead else None


def project(record: Any, now: Optional[float] = None) -> Optional[dict]:
    """The `quota_status.v1` block for a trusted record, or None when it names no window."""
    if not isinstance(record, dict):
        return None
    at = time.time() if now is None else now
    windows = {}
    for name, short in WINDOWS:
        win = _window(record, short)
        if win is not None:
            windows[name] = win
    if not windows:
        return None
    state = _limit_state(record)
    block = {"v": VERSION, **windows, "limit_state": state}
    if state != "allowed":
        block["resumes_at"] = _resumes_at(record, windows, at)
    block["last_checked"] = _epoch(record.get("last_checked"))
    return block


def read(workspace: Path, runtime: Optional[str] = None, now: Optional[float] = None,
         worker: Optional[str] = None) -> Optional[dict]:
    """The block for the core's current login, or with `worker` for the account that pool worker's
    seat was launched on; None when that is unknown (a Codex core or worker has no Claude quota)."""
    if worker is not None:
        seat, runtime = worker_seat(workspace, worker)
        if seat is None:
            return None
    if runtime == "codex":
        return None
    try:
        raw = json.loads(status_read_path("quota-state.json", Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if worker is not None:
        return project(record_for_seat(raw, _seat_account(workspace, seat)), now)
    # record_for_account applies trusted_record to a status line record; a proxy record needs its label.
    return project(qa.record_for_account(raw, _core_account(workspace), workspace), now)


def record_for_seat(payload: Any, digest: Optional[str]) -> Optional[dict]:
    """The record of account `digest` only: the top level when it is that login's (by its own
    trust rule), else that login's entry under `accounts`. An unknown account has none."""
    if not isinstance(payload, dict) or not isinstance(digest, str) or not digest:
        return None
    if payload.get("source") == qa.STATUSLINE_SOURCE:
        top = qa.trusted_record(payload, account=digest)
    else:
        top = payload if payload.get("account") == qa.account_label(digest) else None
    if top is not None:
        return top
    held = payload.get("accounts")
    entry = held.get(digest) if isinstance(held, dict) else None
    # An `accounts` entry is keyed by its login and carries no `account` of its own.
    return qa.trusted_record({**entry, "account": digest}, account=digest) if isinstance(entry, dict) else None


_WORKER_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def worker_seat(workspace: Path, worker: str) -> tuple:
    """(tmux session, runtime) of the pool worker's current run, as its records name them; (None, None)
    when unread. The session is the seat its launch account is recorded under."""
    if not isinstance(worker, str) or not _WORKER_ID.fullmatch(worker):
        return None, None
    base = Path(workspace) / "state" / "workers" / worker
    try:
        current = json.loads((base / "current.json").read_text(encoding="utf-8"))
        runs = json.loads((base / "incarnations.json").read_text(encoding="utf-8")).get("incarnations")
        run = next(r for r in runs if isinstance(r, dict) and r.get("incarnation_id") == current["incarnation_id"])
        seat = run["tmux"]["session_name"]
    except (OSError, ValueError, AttributeError, KeyError, TypeError, StopIteration):
        return None, None
    if not isinstance(seat, str) or not seat or run.get("ended_at") is not None:
        return None, None
    return seat, run.get("runtime") or "claude"


def _seat_account(workspace: Path, seat: str) -> Optional[str]:
    """The digest of the account the worker seat was launched with; None when unrecorded or unread."""
    try:
        import core_limit_hold
        return core_limit_hold.running_account(Path(workspace), seat)
    except Exception:  # noqa: BLE001 -- an unreadable launch record is an unknown account
        return None


def _core_account(workspace: Path) -> Optional[str]:
    """The digest of the account the core is signed in to, as the recovery record reads it."""
    try:
        import core_limit_hold
        return core_limit_hold.launch_identity(Path(workspace))[1]
    except Exception:  # noqa: BLE001 -- an unreadable identity is an unknown account
        return None


def moved(old: Optional[dict], new: Optional[dict], min_points: float = MIN_POINTS) -> bool:
    """Whether *new* differs from *old* enough to publish before the hold expires."""
    if (old is None) != (new is None):
        return True
    if old is None or new is None:
        return False
    if old.get("limit_state") != new.get("limit_state"):
        return True
    for name, _short in WINDOWS:
        a, b = old.get(name), new.get(name)
        if (a is None) != (b is None):
            return True
        if a and b and abs(a["used_pct"] - b["used_pct"]) >= min_points:
            return True
    return False


class Debounced:
    """A reader whose value changes only on `moved()` or after `max_hold_s`. Never raises."""

    def __init__(self, reader: Callable[[], Optional[dict]], *, min_points: float = MIN_POINTS,
                 max_hold_s: float = MAX_HOLD_S, clock: Callable[[], float] = time.time):
        self._reader, self._min, self._max, self._clock = reader, min_points, max_hold_s, clock
        self._held: Optional[dict] = None
        self._held_at: Optional[float] = None

    def __call__(self) -> Optional[dict]:
        now = self._clock()
        try:
            new = self._reader()
        except Exception:  # noqa: BLE001 -- a failed read keeps the last published block
            return self._held
        new = new if isinstance(new, dict) else None
        if (self._held_at is None or moved(self._held, new, self._min)
                or now - self._held_at >= self._max):
            self._held, self._held_at = new, now
        return self._held


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args != ["show"]:
        print("usage: quota_status.py show", file=sys.stderr)
        return 2
    print(json.dumps(read(Path(resolve_workspace(migrate=False))), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
