#!/usr/bin/env python3
"""The core's (or a pool worker's) Claude quota as a room-visible status (`quota_status.v1`): one projection, one debounce.

`project()` turns the quota record (`state/quota-state.json`) into the small block the gateway
bridge sends as `health.quota` on its heartbeat, for the s.space agent sidebar. `read()` projects
only a record of the core's own login, by the rule the recovery record and the limit hold use
(`quota_availability.record_for_account`, which holds a status line record to `trusted_record`
and a proxy record to its `acct_` label). With `worker`, a pool worker on the core's Claude folder
gets the core's block; one on its own folder the record of the account its current run was launched
on (`core_limit_hold.seat_launch`): the top level when it is that login's, else its entry under
`accounts`; an unknown account has no block. While the core is between two accounts (its folder
sign-in changed under it and the session is not confirmed there yet) there is no block.
The block carries only the 5-hour and 7-day used percentages and reset times, the limit state, when a limit resumes, and when the
record was last checked; with `scoped`, also each fresh model-scoped weekly lane of the usage report (`scoped_lanes`). Never the account digest, the `accounts` map, headers, the rejection
ledger, the model or anything else in the record.

`Debounced` holds the block steady between meaningful changes, so the heartbeat's own
change check beats early only when a percentage moved by at least one point or the limit state
flipped; otherwise the held block is refreshed at most every five minutes.

    quota_status.py show     the block as it would be sent now, else why there is none (read-only);
                             that reason is a `quota_state.v1` object, never a quota block
    quota_status.py show --scoped    the same with the model-scoped weekly lanes; `weekly_scoped_last`
                             lists those too old to send, each with its age

`unknown()` says why no block is served, when that is known, as the `quota_state.v1` object the bridge
sends as `health.quota_state` in place of the block: `{"v": 1, "state": "unconfirmed", "reason":
"account_changed"}`. It carries no name and no limit state. When the Mac holds a current reading for the account the folder is
signed in to, it also carries `account_reading` (`account_reading()`), marked as that account's, not the session's.

The literal wire example is `contracts/quota_status.v1/heartbeat.json`.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_availability as qa
import quota_record
from workspace_default import resolve_workspace, status_read_path

CAPABILITY = "quota_status.v1"
VERSION = 1
LIMIT_STATES = ("allowed", "overage", "rejected")
WINDOWS = (("five_hour", "5h"), ("seven_day", "7d"))
STATE_CAPABILITY = "quota_state.v1"
UNCONFIRMED = {"v": VERSION, "state": "unconfirmed", "reason": "account_changed"}
# The account's own reading is shown only while it is this fresh (its own `last_checked`).
ACCOUNT_READING_MAX_AGE_S = 600.0
ACCOUNT_SCOPE = "account"
MIN_POINTS = 1.0
HOLD_CEILING_PCT, HOLD_CAP_S = 95.0, 5 * 3600.0     # a report frees a week at or below this; a floor is at most this long
MAX_HOLD_S = 300.0


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _epoch(value: Any) -> Optional[int]:
    n = _num(value)
    if n is not None:
        return int(n)
    at = qa.parse_when(value)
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


def _own_report(record: Any, now: float) -> Optional[tuple]:
    """(the record's usage report block, when it was read, its freshness bound in seconds), whatever its age;
    None when undated, or when its all-model week is another account's than the record's own 7-day window."""
    rep = record.get("usage_report") if isinstance(record, dict) else None
    read_at = qa.parse_when(rep.get("read_at")) if isinstance(rep, dict) else None
    ttl = _num(rep.get("stale_after_s")) if isinstance(rep, dict) else None
    if read_at is None or ttl is None or read_at > now + 60:
        return None
    week = _window(record, "7d")
    if quota_record.report_of_another_account(rep, week["resets_at"] if week else None, now):
        return None
    return rep, read_at, ttl


def _report(record: Any, now: float, since: Optional[float] = None) -> Optional[dict]:
    """The record's usage report block while it is fresh (read within its own `stale_after_s`), else None.
    Never one read before `since` (when the session moved to this account)."""
    rep, read_at, ttl = _own_report(record, now) or (None, 0.0, 0.0)
    if rep is None or now - read_at > ttl or (since is not None and read_at < since):
        return None
    return rep


def _lane(win: Any, now: float) -> Optional[dict]:
    used = _num(win.get("used_pct")) if isinstance(win, dict) else None
    if used is None or not math.isfinite(used) or used < 0:
        return None
    reset = _epoch(win.get("resets_at"))
    if reset is not None and reset <= now:
        return None
    return {"used_pct": round(min(used, 100.0), 1), "resets_at": reset}


def _model_lanes(record: Any, now: float, since: Optional[float]) -> list:
    """(lane, when it was read, whether that is fresh) for each model of the usage report, and each one
    kept from an earlier report; most used first. Nothing read before `since` or whose window has reset."""
    rep, report_at, ttl = _own_report(record, now) or ({}, 0.0, 0.0)
    out = []
    for key, own in (("weekly_scoped", False), (quota_record.SCOPED_KEPT, True)):
        for row in rep[key] if isinstance(rep.get(key), list) else []:
            lane = _lane(row, now)
            if lane is None or not isinstance(row.get("model"), str) or not row["model"]:
                continue
            read_at = qa.parse_when(row.get("read_at")) if own else report_at
            if read_at is None or read_at > now + 60 or (since is not None and read_at < since):
                continue
            out.append(({"model": row["model"], **lane}, read_at, now - read_at <= ttl))
    return sorted(out, key=lambda r: -r[0]["used_pct"])


def scoped_lanes(record: Any, now: Optional[float] = None, since: Optional[float] = None) -> list:
    """Each model-scoped weekly lane read within the usage report's bound, whose window has not reset:
    [{"model": <the report's display name>, "used_pct", "resets_at"}], most used first."""
    at = time.time() if now is None else now
    return [lane for lane, _read_at, fresh in _model_lanes(record, at, since) if fresh]


def last_scoped(record: Any, now: Optional[float] = None, since: Optional[float] = None) -> list:
    """The lanes too old for `scoped_lanes`, each with its own `read_at` and `age_s`. Only to be shown with
    that age: never in the block (which has no field for it), and no decision may use it."""
    at = time.time() if now is None else now
    return [{**lane, "read_at": int(read_at), "age_s": int(at - read_at)}
            for lane, read_at, fresh in _model_lanes(record, at, since) if not fresh]


def report_window(record: Any, kind: str, now: Optional[float] = None,
                  since: Optional[float] = None) -> Optional[dict]:
    """The fresh usage report's `kind` row (`session`, `weekly_all`) as a window, else None."""
    at = time.time() if now is None else now
    rep = _report(record, at, since) if isinstance(record, dict) else None
    return _lane(rep.get(kind), at) if rep else None


def _read_at(record: dict, short: str) -> Optional[float]:
    """When the record's `short` window was last read: its `checked_at` when it was kept past a refused
    reading, else the record's last check."""
    kept = record.get(quota_record.CHECKED_AT)
    at = qa.parse_when(kept.get(short)) if isinstance(kept, dict) else None
    return at if at is not None else qa.parse_when(record.get("last_checked"))


def shown_week(record: dict, win: Optional[dict], at: float, since: Optional[float]) -> Optional[tuple]:
    """(the 7-day window to show, when it was read) when a fresh usage report's all-model week is newer than the
    record's own figure and names its reset; None when the figure is used up and still open (the switch goes by
    it), or used up with no known time."""
    rep = report_window(record, "weekly_all", at, since)
    own = _own_report(record, at) if rep is not None else None
    if rep is None or own is None or rep["resets_at"] is None:
        return None
    if win is not None:
        held = _read_at(record, "7d")
        if win["used_pct"] >= 100 and (win["resets_at"] is None or win["resets_at"] > at):
            return None
        if (held is None and win["used_pct"] >= 100) or (held is not None and own[1] <= held):
            return None
    return rep, own[1]


def refused_at(record: Any) -> Optional[float]:
    """When the refusal the record holds began (`exhausted_since`), else None."""
    return qa.parse_when(record.get("exhausted_since")) if isinstance(record, dict) else None


def _freshest_week(record: dict, at: float) -> Optional[dict]:
    """The freshest week figure there was at `at`: the stored one, or a usage report's read before `at` that is newer."""
    stored = _window(record, "7d")
    own = _own_report(record, at + 86400.0)
    rep = _lane((own[0] or {}).get("weekly_all"), at) if own and own[1] <= at else None
    held = _read_at(record, "7d")
    if rep is not None and rep["resets_at"] is not None and (stored is None or (held is not None and own[1] > held)):
        return rep
    return stored


def figures_at(record: Any, at: float) -> dict:
    """What the hold needs of the record as it was at the limit time `at`: the stored 5-hour reset, the stored week
    and when it was read, the freshest week. Kept with the limit, so a later reading does not rewrite them."""
    if not isinstance(record, dict):
        return {"five": None, "week": None, "fresh": None}
    five, week = _window(record, "5h"), _window(record, "7d")
    fresh = _freshest_week(record, at)
    return {"five": (five or {}).get("resets_at"), "five_used": (five or {}).get("used_pct"),
            "week": dict(week, at=_read_at(record, "7d")) if week else None, "fresh": fresh}


def _report_view(L: float, figs: dict, record: Any, now: float, ceiling: float, cap_s: float, held: bool) -> tuple:
    """(R, whether a used-up 5-hour row applies, whether a report frees the week) from the usage report read after L;
    (0, False, False) for none, or for one that cannot be read (a damaged part is no report)."""
    own = _own_report(record, now) if isinstance(record, dict) else None
    read = own[1] if own and own[1] > L else None
    rep = own[0] if read is not None and isinstance(own[0], dict) else {}
    rows = [(rep.get("session"), read), (rep.get(quota_record.SESSION_KEPT), qa.parse_when((rep.get(quota_record.SESSION_KEPT) or {}).get("read_at"))
                                         if isinstance(rep.get(quota_record.SESSION_KEPT), dict) else None)]
    ends = []
    for row, at in rows:
        if not isinstance(row, dict) or at is None or at <= L:
            continue
        used, reset = _num(row.get("used_pct")), qa.parse_when(row.get("resets_at"))
        if used is not None and used >= 100 and reset is not None and reset > at:
            ends.append(min(reset, at + cap_s))
    freed = False
    if held and read is not None:
        rw = _lane(rep.get("weekly_all"), now)
        lanes = [r for key in ("weekly_scoped", quota_record.SCOPED_KEPT) for r in (rep.get(key) if isinstance(rep.get(key), list) else [])]
        stored_at = (figs.get("week") or {}).get("at")
        cur, cur_at = _window(record, "7d"), _read_at(record, "7d")
        newer_100 = bool(cur) and cur["used_pct"] >= 100 and cur_at is not None and cur_at >= read
        freed = (rw is not None and rw["resets_at"] is not None and rw["used_pct"] <= ceiling
                 and (stored_at is None or read > stored_at) and not newer_100
                 and not any((lane := _lane(r, now)) and lane["used_pct"] >= 100 for r in lanes if isinstance(r, dict)))
    return (max(ends) if ends else 0.0), bool(ends), freed


def hold_end(L: float, figs: dict, record: Any, now: float, ceiling: float, cap_s: float) -> tuple:
    """(when an account that hit a limit at `L` naming no reset is tried again, whether that is a guess). One formula:
    end = max(F, W, R). F, the floor: the 5-hour reset stored at L (capped at L + cap_s), else a report's used-up
    5-hour row (the last one kept), else L + cap_s. W, the week's end while the week is held (stored or freshest figure
    above `ceiling`, with a reset ahead) and no qualifying report frees it. R, a report's used-up 5-hour row (at most
    cap_s from when it was read). A qualifying report: read after L and after the stored week; the week at or below
    `ceiling` and with a reset; no model's own week at 100%; no newer stored reading at 100%."""
    cap = L + cap_s
    week, fresh = figs.get("week"), figs.get("fresh")
    resets = [float(w["resets_at"]) for w in (week, fresh) if w and w["used_pct"] > ceiling
              and isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] > L]
    held = bool(resets)
    # As the record names a refusal (the most used window still ahead), a 5-hour window more used than the week, with
    # its reset ahead, explains this one; the week then holds only when it is itself at 100%.
    five = figs.get("five")
    weeks = [w for w in (week, fresh) if w]
    if held and isinstance(five, (int, float)) and five > L and isinstance(figs.get("five_used"), (int, float)) \
            and figs["five_used"] > max(w["used_pct"] for w in weeks) and not any(
                w["used_pct"] >= 100 and isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] > L for w in weeks):
        held, resets = False, []
    try:
        R, used_up, freed = _report_view(L, figs, record, now, ceiling, cap_s, held)
    except Exception:  # noqa: BLE001 - a damaged record is no report: this account's floor and stored week, nothing else
        R, used_up, freed = 0.0, False, False
    five = figs.get("five")
    known = isinstance(five, (int, float)) and five > L
    F = min(float(five), cap) if known else (R if used_up else cap)
    W = max(resets) if held and not freed else 0.0
    end = max(F, W, R)
    return end, (end == cap and not known and not used_up)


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


def project(record: Any, now: Optional[float] = None, scoped: bool = False,
            since: Optional[float] = None, shown: bool = False) -> Optional[dict]:
    """The `quota_status.v1` block for a trusted record, or None when it names no window. A 5-hour
    window the status line did not report comes from a fresh usage report's session row. With `since`
    (when the session moved to the record's account), a usage report read before it gives nothing.
    With `shown` (what the app displays, never what decides) the 7-day window is a newer fresh report's while
    no limit stands, with the report's 5-hour row too when that is newer; `last_checked` is the older shown figure's."""
    if not isinstance(record, dict):
        return None
    at = time.time() if now is None else now
    windows = {}
    for name, short in WINDOWS:
        win = _window(record, short)
        if win is not None:
            windows[name] = win
    if "five_hour" not in windows and (session := report_window(record, "session", at, since)) is not None:
        windows["five_hour"] = session
    if not windows:
        return None
    state = _limit_state(record)
    block = {"v": VERSION, **windows, "limit_state": state}
    if state != "allowed":
        refused = refused_at(record) if state == "rejected" else None
        if refused is not None:
            end = hold_end(refused, figures_at(record, refused), record, at, HOLD_CEILING_PCT, HOLD_CAP_S)[0]
            block["resumes_at"] = int(end) if end > at else None
        else:
            block["resumes_at"] = _resumes_at(record, windows, at)
    block["last_checked"] = _epoch(qa.observed_at(record))
    newer = shown_week(record, windows.get("seven_day"), at, since) if shown and state == "allowed" else None
    if newer:
        read = newer[1]
        five_at = _read_at(record, "5h") if _window(record, "5h") else read
        sess = report_window(record, "session", at, since)
        held = _window(record, "5h") or {}
        used_up = held.get("used_pct", 0) >= 100 and (held.get("resets_at") or 0) > at     # the switch goes by it
        if sess and sess["resets_at"] is not None and read > (five_at or 0) and not used_up:
            block["five_hour"], five_at = sess, read        # one time, true for both figures
        block["seven_day"], block["last_checked"] = newer[0], int(min(read, five_at if five_at is not None else read))
    lanes = scoped_lanes(record, at, since) if scoped else []
    if lanes:
        block["weekly_scoped"] = lanes
    return block


def read(workspace: Path, runtime: Optional[str] = None, now: Optional[float] = None,
         worker: Optional[str] = None,
         own_folder: Optional[Callable[[str], Optional[bool]]] = None, scoped: bool = False) -> Optional[dict]:
    """The block for the core's current login, or for pool worker `worker` (`read_worker`): a worker
    on the core's Claude folder the core's, one on its own folder its own; None when unknown or Codex."""
    if runtime == "codex" and worker is None:
        return None
    with quota_record.seat_read():
        if worker is not None:
            return read_worker(workspace, worker, own_folder, now, scoped)[1]
        record, since = _core_record(workspace)
        return project(record, now, scoped, since, shown=True)


def _core_record(workspace: Path) -> tuple:
    """(the quota record of the core's current login, when it moved to it); no record while it is unknown."""
    between, since = _core_move(workspace)
    raw = _quota_record(workspace)
    if raw is None or between is not False:  # between accounts, or unread: no account's numbers are the core's
        return None, since
    # record_for_account applies trusted_record to a status line record; a proxy record needs its label.
    return qa.record_for_account(raw, _core_account(workspace), workspace), since


def read_last_scoped(workspace: Path, runtime: Optional[str] = None, now: Optional[float] = None) -> list:
    """`last_scoped` for the core's current login; [] when unknown or Codex."""
    if runtime == "codex":
        return []
    record, since = _core_record(workspace)
    return last_scoped(record, now, since)


def unknown(workspace: Path, runtime: Optional[str] = None, worker: Optional[str] = None,
            own_folder: Optional[Callable[[str], Optional[bool]]] = None,
            now: Optional[float] = None, with_basis: bool = False) -> Optional[dict]:
    """Why `read` serves no block, as the `quota_state.v1` object, when the reason is known: the core
    (or a pool worker on the core's Claude folder) is between two accounts. Else None. No name; the folder
    account's own reading rides along as `account_reading` when there is a current one; the bridge
    sends it only to a broker that said it accepts it.
    A worker's run is read before and after, as `read_worker` does: a run replaced meanwhile gets no reason."""
    before = None
    if worker is not None:
        before = worker_account(workspace, worker, own_folder)
        run, _account, worker_runtime, shared = before
        if run is None or worker_runtime == "codex" or not shared:
            return None
        import core_recovery_state
        runtime = core_recovery_state.recorded_runtime(Path(workspace))
    if runtime == "codex" or _core_move(workspace)[0] is not True:
        return None
    if worker is not None and worker_account(workspace, worker, own_folder) != before:
        return None
    out = dict(UNCONFIRMED)
    got, basis = _reading_with_basis(workspace, now)
    if got is not None:
        out["account_reading"] = got
        if with_basis:
            out["_basis"] = basis  # the sender re-checks it at the moment of sending, and never sends it
    return out


def account_reading(workspace: Path, now: Optional[float] = None) -> Optional[dict]:
    """The reading `_reading_with_basis` makes, or None."""
    return _reading_with_basis(workspace, now)[0]


def reading_for_basis(workspace: Path, basis: Any, now: Optional[float] = None) -> Optional[dict]:
    """The reading as it stands now for the folder's account and change generation a reading was taken
    for (`basis`, from `unknown(with_basis=True)`): rebuilt from the record, so its own date and windows
    are checked now, not carried over from when it was captured. None when the basis changed or no
    current reading exists. Called at the moment of sending."""
    try:
        reading, current = _reading_with_basis(workspace, now)
        return reading if reading is not None and current is not None and tuple(basis) == current else None
    except Exception:  # noqa: BLE001 - unsure is not current
        return None


def reading_basis_current(workspace: Path, basis: Any, now: Optional[float] = None) -> bool:
    """Whether `reading_for_basis` has a reading now."""
    return reading_for_basis(workspace, basis, now) is not None


def _folder_basis(workspace: Path) -> Optional[tuple]:
    import core_limit_hold
    change = core_limit_hold.folder_change(Path(workspace))
    keys = ("account", "gen", "since", "epoch", "lineage", "history")
    return None if change is None else tuple(change.get(k) for k in keys)


def _reading_with_basis(workspace: Path, now: Optional[float] = None) -> tuple:
    """(reading, basis) of the account the core's folder is signed in to, for a display while it is
    not known which account the session is on: {"scope": "account", "checked_at", "five_hour",
    "seven_day"} with each window's used_pct and resets_at, from that account's own quota record entry
    (its login checked by `record_for_seat`) for the account of the folder's present sign-in change
    (basis: account, generation, time, read before and after, so a change meanwhile gives none), read
    within ACCOUNT_READING_MAX_AGE_S, its windows not yet reset. (None, None) otherwise. It carries no
    limit state, no resume time and no name: nothing may hold, resume or switch anything by it."""
    try:
        basis = _folder_basis(workspace)
        raw = _quota_record(workspace)
        if basis is None or raw is None:
            return None, None
        at = time.time() if now is None else now
        record = record_for_seat(raw, basis[0])
        checked = _epoch(record.get("last_checked")) if record else None
        if checked is None or not at - ACCOUNT_READING_MAX_AGE_S <= checked <= at:  # never dated ahead of now
            return None, None
        out = {"scope": ACCOUNT_SCOPE, "checked_at": checked}
        for name, short in WINDOWS:
            win = _window(record, short)
            if win is not None and win["resets_at"] is not None and win["resets_at"] > at \
                    and math.isfinite(win["used_pct"]) and win["used_pct"] >= 0:
                out[name] = {"used_pct": min(win["used_pct"], 100.0), "resets_at": win["resets_at"]}
        if len(out) <= 2 or _folder_basis(workspace) != basis:
            return None, None
        return out, basis
    except Exception:  # noqa: BLE001 - no reading is shown rather than a guess
        return None, None


def read_worker(workspace: Path, worker: str, own_folder: Optional[Callable[[str], Optional[bool]]] = None,
                now: Optional[float] = None, scoped: bool = False) -> tuple:
    """(identity, block) for pool worker `worker` from one consistent read: the identity (run id,
    account digest, shared folder) is read before and after the quota, and a change between gives (None, None)."""
    before = worker_account(workspace, worker, own_folder)
    run, account, runtime, shared = before
    if run is None or runtime == "codex" or (account is None and not shared):
        block = None
    elif shared:  # it follows the folder's sign-in: exactly the core's block, under the core's runtime
        import core_recovery_state
        block = read(workspace, runtime=core_recovery_state.recorded_runtime(Path(workspace)), now=now,
                     scoped=scoped)
    else:
        raw = _quota_record(workspace)
        block = project(record_for_seat(raw, account), now, scoped, shown=True) if raw is not None else None
    if worker_account(workspace, worker, own_folder) != before:
        return None, None
    return ((run, account, shared) if block is not None else None), block


def _quota_record(workspace: Path) -> Optional[dict]:
    try:
        raw = json.loads(status_read_path("quota-state.json", Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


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


def worker_run(workspace: Path, worker: str) -> Optional[dict]:
    """The pool worker's current, unended run as its records name it (incarnation id, tmux session,
    runtime); None when unread. The session is the seat its launch account is recorded under."""
    if not isinstance(worker, str) or not _WORKER_ID.fullmatch(worker):
        return None
    base = Path(workspace) / "state" / "workers" / worker
    try:
        current = json.loads((base / "current.json").read_text(encoding="utf-8"))
        runs = json.loads((base / "incarnations.json").read_text(encoding="utf-8")).get("incarnations")
        run = next(r for r in runs if isinstance(r, dict) and r.get("incarnation_id") == current["incarnation_id"])
        seat = run["tmux"]["session_name"]
    except (OSError, ValueError, AttributeError, KeyError, TypeError, StopIteration):
        return None
    rid = run.get("incarnation_id")
    if not isinstance(seat, str) or not seat or run.get("ended_at") is not None or not isinstance(rid, str) or not rid:
        return None
    return {"id": run["incarnation_id"], "seat": seat, "runtime": run.get("runtime") or "claude"}


def worker_account(workspace: Path, worker: str,
                   own_folder: Optional[Callable[[str], Optional[bool]]] = None) -> tuple:
    """(run id, account digest, runtime, shares the core's Claude folder) of the worker's current run.
    Only a launch record naming this run's incarnation id counts; a previous run's never does.
    Without one, the worker shares the core's folder only when `own_folder(worker)` says it has none."""
    run = worker_run(workspace, worker)
    if run is None:
        return None, None, None, False
    try:
        import core_limit_hold as clh
        account, folder = clh.seat_launch(Path(workspace), run["seat"], run["id"])
        core = clh.launch_config_dir()
    except Exception:  # noqa: BLE001 -- an unreadable launch record is an unknown account
        account = folder = core = None
    if folder:
        shared = bool(core) and os.path.realpath(folder) == os.path.realpath(core)
    else:
        try:
            shared = own_folder is not None and own_folder(worker) is False
        except Exception:  # noqa: BLE001 -- unknown is not shared
            shared = False
    if shared:
        account = _core_account(workspace)
    return run["id"], account, run["runtime"], shared


def _core_move(workspace: Path) -> tuple:
    """(is between accounts, when it was confirmed on its folder's new one) for the core; (None, None) unread."""
    try:
        import core_limit_hold
        return core_limit_hold.between_accounts(Path(workspace)), core_limit_hold.moved_at(Path(workspace))
    except Exception:  # noqa: BLE001 -- unread: neither a block nor a reason
        return None, None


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
    lanes = [{r.get("model"): r.get("used_pct") for r in (blk.get("weekly_scoped") or [])} for blk in (old, new)]
    if lanes[0].keys() != lanes[1].keys():
        return True
    return any(abs(lanes[0][m] - lanes[1][m]) >= min_points for m in lanes[0])


class Debounced:
    """A reader whose value changes only on `moved()` or after `max_hold_s`. Never raises.
    With `keyed`, the reader returns (identity, block) from one read: a block is held only for its
    own identity, and a failed read or an unknown identity holds nothing."""

    def __init__(self, reader: Callable[[], Any], *, min_points: float = MIN_POINTS,
                 max_hold_s: float = MAX_HOLD_S, clock: Callable[[], float] = time.time,
                 keyed: bool = False):
        self._reader, self._min, self._max, self._clock = reader, min_points, max_hold_s, clock
        self._keyed = keyed
        self._held: Optional[dict] = None
        self._held_at: Optional[float] = None
        self._held_key: Any = None

    def __call__(self) -> Optional[dict]:
        now = self._clock()
        try:
            got = self._reader()
            key, new = got if self._keyed else (None, got)
        except Exception:  # noqa: BLE001 -- a failed read keeps the last block, unless it is keyed
            if self._keyed:
                self._held = self._held_at = self._held_key = None
            return self._held
        new = new if isinstance(new, dict) else None
        if self._keyed and key is None:
            new = None
        if (self._held_at is None or key != self._held_key or moved(self._held, new, self._min)
                or now - self._held_at >= self._max):
            self._held, self._held_at, self._held_key = new, now, key
        return self._held


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args not in (["show"], ["show", "--scoped"]):
        print("usage: quota_status.py show [--scoped]", file=sys.stderr)
        return 2
    import core_recovery_state
    workspace = Path(resolve_workspace(migrate=False))
    runtime = core_recovery_state.recorded_runtime(workspace)  # as the gateway adapter reads it
    block = read(workspace, runtime=runtime, scoped="--scoped" in args)
    out = block or unknown(workspace, runtime=runtime)
    last = read_last_scoped(workspace, runtime=runtime) if block and "--scoped" in args else None
    if last:
        out = {**block, "weekly_scoped_last": last}
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
