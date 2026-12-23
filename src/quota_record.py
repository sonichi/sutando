#!/usr/bin/env python3
"""One writer of `state/quota-state.json` from Claude Code's own reports, for logins
without the credential proxy: the status line's `rate_limits` and the StopFailure
hook's `error: "rate_limit"`. The record has the proxy's shape (`quotaStateFromHeaders`,
pinned by tests/fixtures/quota-record-shape.parity.json), headers synthesized.

Contract: atomic replace by an owner-only (0600) file; an observation older than `last_checked` is dropped;
`recent_rejections` and `credential_state*` carry across; no usable `rate_limits`,
no write; the lock is waited on briefly, then the observation is skipped.

Per account: each write is keyed by the writing session's login (`claude_account`). The
top level is the core's account only, so readers see the core's numbers; every account's
latest entry is under `accounts`. Another login never changes the core's numbers or status.
An entry continues only the same identified login's; a login with no oauthAccount is advisory.
A session whose folder holds a stored sign-in file stays on its launch account after the folder signs in
to another, and files under the launch account. Any other session is on whatever account its folder is
signed in to; after that sign-in changes under it, it files nothing until it is confirmed there
(core_limit_hold.observe_session_use: the folder has read the same for the settle period and the session's
transcript records a served reply to a request started after it). The settle period only withholds; it
proves no account. After a change every reading is filed only when the transcript ties it to a request
started after the period and its windows do not contradict the folder's account; a limit is not filed at
all, since a failure names no request. A session that is neither the core nor a pool worker is held to the
same from the first change of its folder on record. What cannot be read is withheld: no account is a default.
No session's write changes the top level while the core is between accounts.
Each identified entry carries `identity` (email, organisation, a display label), so two organisations
under one email read apart; an entry written before that has none until its login writes again.

Usage report: `record_usage_report` files the plan rows of Claude Code's `/usage` report (SDKUsageReport,
an experimental type), fetched by a fresh CLI on the session's folder, under that folder's sign-in, as the
entry's `usage_report` block, which a status line write carries across; never while the session runs on
another account than its folder. Unknown row kinds are ignored; a report with no row list writes nothing.
A report and a 7-day window that are both open and end at different times are two accounts': such a
report is not filed beside that window, and a status line write does not carry one across.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

SOURCE = "statusline"
QUOTA_FILE = "quota-state.json"
MAX_RECENT_REJECTIONS = 20  # the proxy's MAX_RECENT_REJECTIONS
P = "anthropic-ratelimit-unified-"
WINDOWS = (("five_hour", "5h"), ("seven_day", "7d"))
LOCK_WAIT_S = 0.5


def iso(epoch: float) -> str:
    """The proxy's `Date.toISOString()` shape: UTC, milliseconds, `Z`."""
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _parse_iso(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def windows_from_statusline(status: Any) -> Optional[dict]:
    """{"5h": (used 0-100, resets_at epoch), ...} for each window reported whole;
    None when `rate_limits` is absent, empty, or carries a window missing a field."""
    limits = status.get("rate_limits") if isinstance(status, dict) else None
    if not isinstance(limits, dict):
        return None
    out = {}
    for key, short in WINDOWS:
        if key not in limits or limits[key] is None:
            continue
        win = limits[key]
        used = _number(win.get("used_percentage")) if isinstance(win, dict) else None
        reset = _number(win.get("resets_at")) if isinstance(win, dict) else None
        if used is None or reset is None:
            return None
        out[short] = (used, reset)
    return out or None


def _fraction(used: float) -> str:
    return format(round(used / 100.0, 6), "g")


def synth_headers(windows: dict, status: str) -> dict:
    headers = {f"{P}status": status}
    for short, (used, reset) in windows.items():
        headers[f"{P}{short}-utilization"] = _fraction(used)
        headers[f"{P}{short}-reset"] = str(int(reset))
    return headers


def _ledger(prev: dict) -> list:
    led = prev.get("recent_rejections")
    return [r for r in led if isinstance(r, dict) and isinstance(r.get("ts"), str)
            and isinstance(r.get("status"), (int, float)) and not isinstance(r.get("status"), bool)
            ] if isinstance(led, list) else []


def _carry(prev: dict, state: dict) -> None:
    if isinstance(prev.get("credential_state"), str):
        for k in ("credential_state", "credential_state_detail", "credential_state_at"):
            state[k] = prev.get(k)
    if isinstance(prev.get(USAGE_REPORT), dict):
        state[USAGE_REPORT] = prev[USAGE_REPORT]


def report_of_another_account(report: Any, reset_7d: Any, now: float) -> bool:
    """Whether a usage report's all-model week and a status line's 7-day window (`reset_7d`, epoch or
    ISO) are both still open and end at different times: they were read on two accounts. Unread is False."""
    week = report.get("weekly_all") if isinstance(report, dict) else None
    mine = _parse_iso(week.get("resets_at")) if isinstance(week, dict) else None
    theirs = _number(reset_7d) if _number(reset_7d) is not None else _parse_iso(reset_7d)
    if mine is None or theirs is None:
        return False
    try:
        from core_limit_hold import windows_apart
        return windows_apart({"seven_day": mine}, {"seven_day": theirs}, now)
    except Exception:  # noqa: BLE001
        return False


USAGE_REPORT = "usage_report"
MAX_SCOPED_LANES = 4


def _row_window(row: dict) -> Optional[dict]:
    """The row's window; a percent over 100 is a limit reached (100), a negative or non-finite one no window."""
    used = _number(row.get("percent"))
    if used is None or not math.isfinite(used) or used < 0:
        return None
    reset = _parse_iso(row.get("resets_at"))
    return {"used_pct": round(min(used, 100.0), 1), "resets_at": iso(reset) if reset is not None else None}


def lanes_from_usage_report(report: Any) -> Optional[dict]:
    """{"weekly_scoped": [{model, used_pct, resets_at}], "weekly_all"?, "session"?} from a usage
    report's `rate_limits.limits`; None when no row is usable. Unknown kinds and malformed rows are skipped."""
    limits = report.get("rate_limits") if isinstance(report, dict) else None
    rows = limits.get("limits") if isinstance(limits, dict) else None
    if not isinstance(rows, list):
        return None
    out: dict = {"weekly_scoped": []}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("kind"), str):
            continue
        win = _row_window(row)
        if win is None:
            continue
        kind = row["kind"]
        if kind == "weekly_scoped":
            scope = row.get("scope") if isinstance(row.get("scope"), dict) else {}
            model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
            name = model.get("display_name")
            name = " ".join(re.sub(r"[^A-Za-z0-9 .\-]", "", name).split())[:40] if isinstance(name, str) else ""
            if name and len(out["weekly_scoped"]) < MAX_SCOPED_LANES:
                out["weekly_scoped"].append({"model": name, **win})
        elif kind in ("weekly_all", "session") and kind not in out:
            out[kind] = win
    return out if out["weekly_scoped"] or len(out) > 1 else None


def record_from_usage_report(prev: Any, lanes: dict, observed_at: float, stale_after_s: float) -> Optional[dict]:
    """The entry with its `usage_report` block replaced by `lanes`, read at `observed_at`; None (no
    write) when the entry already holds a later report. Every other field is left as it is."""
    prev = prev if isinstance(prev, dict) else {}
    held = prev.get(USAGE_REPORT) if isinstance(prev.get(USAGE_REPORT), dict) else {}
    before = _parse_iso(held.get("read_at"))
    if before is not None and observed_at < before:
        return None
    if report_of_another_account(lanes, prev.get("resets_at_7d"), observed_at):
        return None
    state = {**prev, USAGE_REPORT: {**lanes, "read_at": iso(observed_at),
                                    "stale_after_s": int(stale_after_s)}}
    state.setdefault("source", SOURCE)
    return state


def _model(status: Any) -> str:
    m = status.get("model") if isinstance(status, dict) else None
    mid = m.get("id") if isinstance(m, dict) else m
    return mid if isinstance(mid, str) else ""


def rejected_at(rec: Any) -> Optional[float]:
    """When the record's standing rejection was observed (the latest of its stamps), else None."""
    if not isinstance(rec, dict) or rec.get("limit_state") == "overage":
        return None
    headers = rec.get("headers") if isinstance(rec.get("headers"), dict) else {}
    rejected = (rec.get("rejected_by") == "stopfailure" or rec.get("limit_state") == "rejected"
                or headers.get(f"{P}status") == "rejected")
    if not rejected:
        return None
    stamps = [_parse_iso(rec.get("exhausted_since"))]
    if headers.get(f"{P}status") == "rejected":
        stamps.append(_parse_iso(rec.get("last_checked")))
    stamps += [_parse_iso(r.get("ts")) for r in _ledger(rec) if r.get("status") == 429]
    known = [t for t in stamps if t is not None]
    return max(known) if known else float("inf")


def _rejection_holds(prev: dict, windows: dict, observed: float, bound: bool) -> bool:
    """A rejection stands until this account itself observes, after the rejection, a reply
    whose numbers moved with every window under its limit. Unbound records never clear one."""
    since = rejected_at(prev)
    if since is None:
        return False
    if not bound or not observed > since:
        return True
    old = prev.get("rejected_numbers")
    if not isinstance(old, dict):
        old = prev.get("headers") if isinstance(prev.get("headers"), dict) else {}
    moved = any(old.get(f"{P}{s}-utilization") != _fraction(u) or old.get(f"{P}{s}-reset") != str(int(r))
                for s, (u, r) in windows.items())
    return not (moved and all(u < 100 for u, _r in windows.values()))


def record_from_statusline(prev: Any, status: Any, observed_at: float,
                           now: Optional[float] = None, bound: bool = True) -> Optional[dict]:
    """The record one status line observation writes, or None for no write (no
    usable `rate_limits`, or older than the record on disk)."""
    prev = prev if isinstance(prev, dict) else {}
    windows = windows_from_statusline(status)
    if windows is None:
        return None
    checked = _parse_iso(prev.get("last_checked"))
    if checked is not None and observed_at < checked:
        return None
    held = _rejection_holds(prev, windows, observed_at, bound)
    at = iso(observed_at)
    state: dict = {
        "available": not held,
        "last_checked": at,
        "headers": synth_headers(windows, "rejected" if held else "allowed"),
        "recent_rejections": _ledger(prev),
    }
    model = _model(status)
    if model:
        state["last_request"] = {"model": model, "at": at}
    elif isinstance(prev.get("last_request"), dict):
        state["last_request"] = prev["last_request"]
    _carry(prev, state)
    for short, (used, reset) in windows.items():
        state[f"utilization_{short}"] = float(_fraction(used))
        state[f"resets_at_{short}"] = iso(reset)
    if report_of_another_account(state.get(USAGE_REPORT), state.get("resets_at_7d"), observed_at):
        del state[USAGE_REPORT]
    state["limit_state"] = "rejected" if held else "allowed"
    if held:
        for k in ("exhausted_since", "rejected_by", "rejected_until", "rejected_numbers"):
            if k in prev:
                state[k] = prev[k]
    state["source"] = SOURCE
    return state


def record_with_rate_limit(prev: Any, at: float, detail: str = "") -> dict:
    """The record after a StopFailure `rate_limit`: a 429 in the ledger, and the
    record rejected until the reset of its most-used window still ahead."""
    prev = prev if isinstance(prev, dict) else {}
    headers = dict(prev["headers"]) if isinstance(prev.get("headers"), dict) else {}
    headers[f"{P}status"] = "rejected"
    best = None
    for short in ("5h", "7d"):
        try:
            u = float(headers.get(f"{P}{short}-utilization"))
            r = float(headers.get(f"{P}{short}-reset"))
        except (TypeError, ValueError):
            continue
        if r > at and (best is None or (u, r) > best):
            best = (u, r)
    rej = {"ts": iso(at), "status": 429, "source": "stopfailure", "snippet": detail[:2048]}
    last = prev.get("last_request")
    if isinstance(last, dict) and isinstance(last.get("model"), str):
        rej["model"] = last["model"]
    ledger = (_ledger(prev) + [rej])[-MAX_RECENT_REJECTIONS:]
    state = {**prev, "headers": headers, "recent_rejections": ledger, "available": False,
             "limit_state": "rejected", "exhausted_since": iso(at), "rejected_by": "stopfailure"}
    state.pop("rejected_until", None)
    state["rejected_numbers"] = {k: v for k, v in headers.items()
                                 if k.endswith(("-utilization", "-reset"))}
    if best is not None:
        state["rejected_until"] = best[1]
    if not prev:
        state["source"] = SOURCE
    return state


def observed_at(status: Any, now: Optional[float] = None) -> float:
    """When the numbers were last current. The status line re-renders on a timer
    with the last numbers it has; its transcript moves only with the session."""
    now = time.time() if now is None else now
    path = status.get("transcript_path") if isinstance(status, dict) else None
    if isinstance(path, str) and path:
        try:
            return min(now, os.stat(path).st_mtime)
        except OSError:
            pass
    return now


def quota_path(workspace=None) -> Path:
    from workspace_default import resolve_workspace, status_path
    return status_path(QUOTA_FILE, Path(workspace) if workspace is not None else resolve_workspace())


def read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def recorded_label(workspace, key: Optional[str]) -> Optional[str]:
    """The display label the record keeps for account `key` (a digest), else None. Read-only."""
    from claude_account import stored_identity
    from workspace_default import status_read_path
    if not key:
        return None
    rec = read(status_read_path(QUOTA_FILE, Path(workspace)))
    held = rec.get("accounts") if isinstance(rec.get("accounts"), dict) else {}
    for entry in (held.get(key), rec if rec.get("account") == key else None):
        named = stored_identity(entry)
        if named:
            return named["label"]
    return None


def write_atomic(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _update(workspace, build, wait: float) -> bool:
    from file_lock import try_lock_fd, unlock_fd
    path = quota_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path.with_name(path.name + ".lock")), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        deadline = time.monotonic() + wait
        while not try_lock_fd(fd):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        try:
            state = build(read(path))
            if state is None:
                return False
            write_atomic(path, state)
            return True
        finally:
            unlock_fd(fd)
    finally:
        os.close(fd)


MAX_ACCOUNTS = 8
_OWN_KEYS = ("accounts", "account")


def _entry(rec: Any) -> dict:
    return {k: v for k, v in rec.items() if k not in _OWN_KEYS} if isinstance(rec, dict) else {}


def route(prev: Any, key: str, is_core: bool, build, bound: bool = True,
          identity: Optional[dict] = None) -> Optional[dict]:
    """Apply `build` to this account's entry. The top level stays the core's account, so
    existing readers see only the core; every account's latest is kept under `accounts`.
    An entry is seeded only from the same identified account's; an unbound one from nothing.
    `identity` (claude_account.account_identity) names the entry; without one its earlier name stays."""
    prev = prev if isinstance(prev, dict) else {}
    accounts = {k: v for k, v in (prev.get("accounts") or {}).items() if isinstance(v, dict)} \
        if isinstance(prev.get("accounts"), dict) else {}
    if not bound:
        seed = {}
    elif is_core and prev.get("account") == key:
        seed = _entry(prev)
    else:  # a non-core login, or one just promoted to the top: its own keyed history
        seed = accounts.get(key, {})
    entry = build(seed)
    if entry is None:
        return None
    from claude_account import stored_identity
    named = stored_identity({"identity": identity}) or stored_identity(seed)
    entry = {k: v for k, v in entry.items() if k != "identity"}
    if bound and named:
        entry["identity"] = named
    accounts[key] = entry
    while len(accounts) > MAX_ACCOUNTS:
        oldest = min((k for k in accounts if k != key), key=lambda k: str(accounts[k].get("last_checked") or ""))
        del accounts[oldest]
    out = {**entry, "account": key} if is_core else dict(prev)
    out["accounts"] = accounts
    return out


def _who(workspace, config_dir: Optional[str], core_dir: Optional[str], change: Optional[tuple]) -> tuple:
    """(key, is the core's account, is an identified account, its readable identity) for the
    writing session, whose folder's account `change` (_account_change) was read once."""
    from claude_account import account_key, core_config_dir, identity_for, is_identified, same_login
    config_dir = config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or None
    core_dir = core_dir if core_dir is not None else core_config_dir()
    key = account_key(config_dir)
    launched = change[0] if change and change[1] == key else None
    if launched:  # still on its launch account: never the folder's new sign-in, nor its name
        key, bound, identity = launched, True, None
    else:
        bound = is_identified(key)
        identity = identity_for(config_dir, key) if bound else None
    running = _core_running(workspace)  # its launch account, until it restarts or moves in place
    is_core = bound and (key == running if running else not launched and same_login(config_dir, core_dir))
    # While the core itself is between accounts no session's write is the core's: the top level stays.
    return key, is_core and not _core_between(workspace), bound, identity


def _core_between(workspace) -> bool:
    try:
        from core_limit_hold import between_accounts
        return between_accounts(Path(workspace)) is not False
    except Exception:  # noqa: BLE001 — unread: no write is taken for the core's
        return True


def _withheld(workspace, now: Optional[float], status: Any = None, limit: bool = False,
              transcript: Any = None) -> bool:
    """Whether what a session reports must not be filed under its folder's account
    (core_limit_hold.reading_withheld, limit_withheld). These only withhold; none says which account
    it is. What cannot be read is withheld too: no account is a default."""
    try:
        import core_limit_hold as clh
        ws = Path(workspace)
        return clh.limit_withheld(ws, transcript=transcript) if limit else clh.reading_withheld(ws, status, now=now)
    except Exception:  # noqa: BLE001
        return True


def _without_windows(workspace, status: Any, now: Optional[float]) -> Any:
    """`status` without the usage windows that are not known to be the folder's account's
    (core_limit_hold.windows_left_out); None when that cannot be read or none is left: nothing is filed."""
    try:
        from core_limit_hold import windows_left_out
        out = windows_left_out(Path(workspace), status, now=now)
    except Exception:  # noqa: BLE001
        return None
    if not out:
        return status
    kept = {k: v for k, v in status["rate_limits"].items() if k not in out}
    return {**status, "rate_limits": kept} if windows_from_statusline({"rate_limits": kept}) else None


UNREAD = ("", "", "unread")


def _account_change(workspace) -> Optional[tuple]:
    """(on, now_on, held, pending or likely) when this session's folder is signed in to another account
    than the one the session is known to use; None when it is not. UNREAD when that cannot be read:
    nothing is filed then. Digests only."""
    try:
        from core_limit_hold import session_account_change
        return session_account_change(Path(workspace))
    except Exception:  # noqa: BLE001
        return UNREAD


def _between_accounts(change: Optional[tuple]) -> bool:
    """Whether this session's folder changed its sign-in under it and the session is not confirmed
    there yet: what it reports cannot be filed under either account for certain."""
    from core_limit_hold import HELD
    return bool(change) and change[2] != HELD


def moved_at(workspace) -> Optional[float]:
    """When this session was confirmed on the account its folder changed to under it (this launch), else
    None: a usage report read before then was not read for the session as it runs now."""
    try:
        from core_limit_hold import session_moved_at
        return session_moved_at(Path(workspace))
    except Exception:  # noqa: BLE001
        return None


def _core_running(workspace) -> Optional[str]:
    try:
        from core_limit_hold import account_in_use
        return account_in_use(Path(workspace))
    except Exception:  # noqa: BLE001
        return None


def record_statusline(workspace, status: Any, now: Optional[float] = None,
                      config_dir: Optional[str] = None, core_dir: Optional[str] = None) -> bool:
    """Record one status line observation under the session's account; True when written.
    `config_dir` defaults to the session's CLAUDE_CONFIG_DIR, `core_dir` to the core's."""
    change = _account_change(workspace)
    if windows_from_statusline(status) is None or _between_accounts(change):
        return False
    if _withheld(workspace, now, status=status):
        return False
    status = _without_windows(workspace, status, now)
    if status is None:
        return False
    seen = observed_at(status, now)
    key, is_core, bound, identity = _who(workspace, config_dir, core_dir, change)
    return _update(workspace, lambda prev: route(
        prev, key, is_core,
        lambda e: record_from_statusline(e, status, seen, now, bound=bound), bound, identity), LOCK_WAIT_S)


def session_off_its_folder(workspace) -> bool:
    """Whether this session makes its requests on another account than its folder's sign-in (held,
    pending or likely): a fresh CLI on that folder then reports an account the session is not on."""
    return _account_change(workspace) is not None


def record_usage_report(workspace, report: Any, stale_after_s: float, now: Optional[float] = None,
                        config_dir: Optional[str] = None, core_dir: Optional[str] = None,
                        probed: Optional[str] = None) -> bool:
    """Record one usage report, which a fresh CLI on `config_dir` fetched, under that folder's sign-in;
    True when written. Nothing is written for a report with no row list, while the session is on
    another account than its folder, or when the folder's sign-in is no longer `probed` (its account key)."""
    lanes = lanes_from_usage_report(report)
    if lanes is None or session_off_its_folder(workspace):
        return False
    at = time.time() if now is None else now
    key, is_core, bound, identity = _who(workspace, config_dir, core_dir, None)
    if not bound or (probed is not None and key != probed):  # the key it is filed under is the one probed
        return False
    return _update(workspace, lambda prev: route(
        prev, key, is_core, lambda e: record_from_usage_report(e, lanes, at, stale_after_s),
        bound, identity), LOCK_WAIT_S)


def record_rate_limit(workspace, now: Optional[float] = None, detail: str = "",
                      config_dir: Optional[str] = None, core_dir: Optional[str] = None,
                      transcript: Any = None) -> bool:
    """Record one StopFailure `rate_limit` under the session's account; True when written. After the
    session's folder changed its sign-in under it, only a failure whose own turn (by the entry's parent
    chain in `transcript`) began after the settle period is filed (core_limit_hold.limit_withheld):
    any other may be the old account's, and is filed under no account."""
    at = time.time() if now is None else now
    change = _account_change(workspace)
    if change is UNREAD or _withheld(workspace, at, limit=True, transcript=transcript):
        return False
    held = change if change and not _between_accounts(change) else None
    key, is_core, bound, identity = _who(workspace, config_dir, core_dir, held)
    return _update(workspace, lambda prev: route(
        prev, key, is_core, lambda e: record_with_rate_limit(e, at, detail), bound, identity), 2.0)
