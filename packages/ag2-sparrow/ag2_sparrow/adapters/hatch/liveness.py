"""Whether a Sparrow lock holder is serving, wedged or refused: the one rule the hook's fetch and the
keepawake both read.

A holder counts as serving only by a recent successful poll of its own (its status file, same pid),
never by its process being alive. One snapshot binds the lock record, the live holder and the status,
so a decision names one generation (pid, process start, lock taken at) that a stop can check again.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from ... import _dirs, workspace_lock
from ...persisted_number import bounded_number

# A healthy bridge's long poll is answered every ~35 s; two missed answers is not serving.
SERVING_FRESH_S = 90.0
# No good poll for this long while holding the lock is wedged, not slow: an empty poll is answered
# in 31-35 s, read timeouts pass as empty polls for 180 s and backoff caps at 60 s.
WEDGED_AFTER_S = 600
# A rejected token is tried again this often, and at once when the token file changes.
TOKEN_RETRY_S = 3600
# The status field the bridge writes; the prefix reads a status an older bridge wrote.
AUTH_REJECTED_FIELD = "auth_rejected"
AUTH_REJECTED_PREFIX = "auth rejected"
NONE, SERVING, WEDGED = "none", "serving", "wedged"
_TS_MAX = 1e11


def state_dir(cfg: dict) -> Path:
    return Path(cfg.get("STATE_DIR") or _dirs.state_dir())


def instance(cfg: dict) -> str:
    return (cfg["GATEWAY_INSTANCE"] if "GATEWAY_INSTANCE" in cfg
            else os.environ.get("GATEWAY_INSTANCE") or "").strip()


def read_status(state: Path, inst: str) -> "dict | None":
    """Sparrow's status file, read once; None when it cannot be read as an object."""
    from . import cli
    try:
        status = json.loads(cli.sparrow_status_path(state, inst).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return status if isinstance(status, dict) else None


def auth_refused(status: "dict | None") -> bool:
    status = status or {}
    if status.get("connected") is True:
        return False
    if AUTH_REJECTED_FIELD in status:
        return status[AUTH_REJECTED_FIELD] is True
    error = status.get("error")
    return isinstance(error, str) and error.startswith(AUTH_REJECTED_PREFIX)


def snapshot(cfg: dict) -> dict:
    """{pid, record, status}: the live lock holder (None when none), its lock record and the status.
    A pid now running another process (its start differs from the record's) is no holder, as for the lock."""
    from . import cli
    state, inst = state_dir(cfg), instance(cfg)
    record = cli._lock_record(state, inst)
    pid = (record or {}).get("pid")
    alive = (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and not cli.process_gone(pid)
             and not workspace_lock._holder_is_dead(record, workspace_lock._host_label()))
    return {"pid": pid if alive else None, "record": record, "status": read_status(state, inst)}


def generation(snap: dict) -> tuple:
    """What names the holder a decision was made about: pid, process start, when it took the lock."""
    record = snap.get("record") or {}
    return snap.get("pid"), record.get("proc_start"), record.get("acquired_at")


def _last_ok(snap: dict) -> "float | None":
    return bounded_number((snap.get("status") or {}).get("last_ok_ts"), 0, _TS_MAX)


def holder_state(snap: dict, now: float) -> str:
    """NONE (no live holder), SERVING (its own status shows a good poll within SERVING_FRESH_S), else WEDGED."""
    pid = snap.get("pid")
    if pid is None:
        return NONE
    status, last_ok = snap.get("status") or {}, _last_ok(snap)
    fresh = last_ok is not None and -SERVING_FRESH_S <= now - last_ok <= SERVING_FRESH_S
    return SERVING if status.get("pid") == pid and status.get("connected") is True and fresh else WEDGED


def wedged(snap: dict, now: float) -> bool:
    """A live holder with no good poll for WEDGED_AFTER_S, counted from the later of its last good poll
    and taking the lock; never one whose token was refused."""
    if snap.get("pid") is None or auth_refused(snap.get("status")):
        return False
    began = bounded_number((snap.get("record") or {}).get("acquired_at"), 0, _TS_MAX)
    since = max([t for t in (_last_ok(snap), began) if t is not None], default=None)
    return since is not None and now - since >= WEDGED_AFTER_S


def token_retry_due(cfg: dict, now: float) -> bool:
    """Whether to talk to the gateway with the relay token now: always unless it was refused, then
    once the token file is newer than that refusal or TOKEN_RETRY_S after it."""
    from . import cli
    status = read_status(state_dir(cfg), instance(cfg))
    if not auth_refused(status):
        return True
    refused = bounded_number(status.get("ts"), 0, _TS_MAX) or 0
    try:
        changed = cli.device_env_path().stat().st_mtime
    except OSError:
        changed = None
    return (changed is not None and changed > refused) or now - refused >= TOKEN_RETRY_S
