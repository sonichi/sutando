#!/usr/bin/env python3
"""One writer of `state/quota-state.json` from Claude Code's own reports, for logins
without the credential proxy: the status line's `rate_limits` and the StopFailure
hook's `error: "rate_limit"`. The record has the proxy's shape (`quotaStateFromHeaders`,
pinned by tests/fixtures/quota-record-shape.parity.json), headers synthesized.

Contract: atomic replace by an owner-only (0600) file; an observation older than `last_checked` is dropped;
`recent_rejections` and `credential_state*` carry across; no usable `rate_limits`,
no write; the lock is waited on briefly, then the observation is skipped.

A status line reading is dated by the session's last API reply (the newest served assistant turn in its
transcript, or its subagents'), never by the transcript's last change: the status line re-renders the
last numbers it holds. No reply found, no write. Only the core and pool workers (`session_seat`) whose launch
record names their account write, and only under the account they make their requests on; another
session's, or an untracked one's, cannot be told apart from its folder's current sign-in. Within an entry's
still-open window a lower reading, or one whose reset differs, is refused; a reading of a window that
has ended is refused. Each status line decision is one line of `logs/quota-statusline-history.jsonl`.

Per account: each write is keyed by the writing session's login (`claude_account`). The
top level is the core's account only, so readers see the core's numbers; every account's
latest entry is under `accounts`. Another login never changes the core's numbers or status.
An entry continues only the same identified login's; a login with no oauthAccount is advisory.
A session still on its launch account after its folder signs in to another files under the launch account;
one that uses the new sign-in from its next request files nothing until a reading shows the new account's windows.
Each identified entry carries `identity` (email, organisation, a display label), so two organisations
under one email read apart; an entry written before that has none until its login writes again.

Usage report: `record_usage_report` files the plan rows of Claude Code's `/usage` report (SDKUsageReport,
an experimental type), fetched by a fresh CLI on the session's folder, under that folder's sign-in, as the
entry's `usage_report` block, which a status line write carries across; never while the session runs on
another account than its folder. Unknown row kinds are ignored; a report with no row list writes nothing.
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
TRANSCRIPT_TAIL_BYTES = 256 * 1024
MAX_SUBAGENT_TRANSCRIPTS = 4
RESET_SLACK_S = 60.0
HISTORY_FILE = "quota-statusline-history.jsonl"
DATED_BY, DATED_BY_REPLY = "dated_by", "reply"
MAX_HISTORY_BYTES = 512 * 1024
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


def statusline_refusal(prev: Any, windows: dict, observed: float) -> Optional[str]:
    """Why a reading taken at `observed` cannot replace the entry `prev`, else None. Usage only grows
    within a window, and one account's window has one reset: against an entry this writer dated by a
    tracked session's reply (`dated_by`), a lower or re-dated open window is a stale or misfiled
    reading, and is refused, never merged. An entry without that provenance is not held to it."""
    prev = prev if isinstance(prev, dict) else {}
    checked = _parse_iso(prev.get("last_checked"))
    if checked is not None and observed < checked:
        return "older than the record"
    if prev.get(DATED_BY) != DATED_BY_REPLY:
        return None
    for short, (used, reset) in windows.items():
        held_reset = _parse_iso(prev.get(f"resets_at_{short}"))
        held_used = _number(prev.get(f"utilization_{short}"))
        if held_reset is None or held_used is None:
            continue
        if held_reset > observed:
            if abs(reset - held_reset) > RESET_SLACK_S:
                return f"{short} reset differs from the open window"
            if float(_fraction(used)) < held_used:
                return f"{short} lower within its window"
        elif reset <= held_reset + RESET_SLACK_S:
            return f"{short} window has ended"
    return None


def record_from_statusline(prev: Any, status: Any, observed_at: float,
                           now: Optional[float] = None, bound: bool = True) -> Optional[dict]:
    """The record one status line observation writes, or None for no write (no usable
    `rate_limits`, or a reading statusline_refusal refuses)."""
    prev = prev if isinstance(prev, dict) else {}
    windows = windows_from_statusline(status)
    if windows is None or statusline_refusal(prev, windows, observed_at) is not None:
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
    state["limit_state"] = "rejected" if held else "allowed"
    state[DATED_BY] = DATED_BY_REPLY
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


def _last_reply(path: Path) -> Optional[float]:
    """When transcript `path` last recorded a provider-served turn, from a bounded read of its tail."""
    from core_limit_hold import served_turn
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - TRANSCRIPT_TAIL_BYTES))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and served_turn(entry) is not None:
            at = _parse_iso(entry.get("timestamp"))
            if at is not None:
                return at
    return None


def observed_at(status: Any, now: Optional[float] = None) -> Optional[float]:
    """When the numbers were last current: the session's newest API reply, in its transcript or its
    subagents' (one process, one set of numbers); None when none is found. Not the transcript's last
    change, which hooks, queued messages and titles move with no reply."""
    now = time.time() if now is None else now
    path = status.get("transcript_path") if isinstance(status, dict) else None
    if not isinstance(path, str) or not path:
        return None
    main = Path(path)
    best = _last_reply(main)
    try:
        subs = sorted((main.with_suffix("") / "subagents").glob("agent-*.jsonl"),
                      key=lambda p: p.stat().st_mtime, reverse=True)[:MAX_SUBAGENT_TRANSCRIPTS]
    except OSError:
        subs = []
    for sub in subs:
        at = _last_reply(sub)
        if at is not None and (best is None or at > best):
            best = at
    return None if best is None else min(now, best)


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


def _who(workspace, config_dir: Optional[str], core_dir: Optional[str], change: Optional[tuple],
         core_on: Optional[str] = None) -> tuple:
    """(key, is the core's account, is an identified account, its readable identity) for the
    writing session, whose folder's account `change` (_account_change) was read once. `core_on` is
    the core's account in use when the writer is the core, from its own launch snapshot."""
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
    running = core_on or _core_running(workspace)  # its launch account, until it restarts or moves in place
    is_core = bound and (key == running if running else not launched and same_login(config_dir, core_dir))
    return key, is_core, bound, identity


def _seat(env=None) -> Optional[str]:
    """"core" or the pool worker's seat for the session `env` describes; None for any other session,
    whose account cannot be told apart from its folder's current sign-in, or when unread."""
    try:
        from core_limit_hold import session_seat
        known, seat = session_seat(env)
    except Exception:  # noqa: BLE001
        return None
    return (seat or "core") if known else None


def _tracked(workspace, env=None) -> tuple:
    """(seat, the account the session makes its requests on, the launch record both come from) for the core
    or a pool worker whose own launch record (core_limit_hold.own_launch_record, read once) names its account.
    The account is None when that record is missing, null, corrupt, unread or another launch's: untracked
    is not "unchanged", and writes nothing. Every later check on the write path uses the same record."""
    seat = _seat(env)
    if seat is None:
        return None, None, None
    try:
        from core_limit_hold import account_in_use, own_launch_record
        snap = own_launch_record(Path(workspace), env)
        if snap is None:
            return seat, None, None
        return seat, account_in_use(Path(workspace), None if seat == "core" else seat, record=snap), snap
    except Exception:  # noqa: BLE001
        return seat, None, None


def _account_change(workspace, env=None, record: Optional[dict] = None) -> Optional[tuple]:
    """(on, now_on, held, pending or likely) when this session's folder is signed in to another account
    than the one the session is known to use; else None, unread included. Digests only."""
    try:
        from core_limit_hold import session_account_change
        return session_account_change(Path(workspace), env, record)
    except Exception:  # noqa: BLE001 — unread is today's routing, never a guess
        return None


def _between_accounts(change: Optional[tuple]) -> bool:
    """Whether this session takes its folder's new sign-in from its next request and no reading has
    proved it there yet: what it reports cannot be filed under either account for certain."""
    from core_limit_hold import HELD
    return bool(change) and change[2] != HELD


def _of_account_left(workspace, status: Any, now: Optional[float], env=None, record: Optional[dict] = None) -> bool:
    try:
        from core_limit_hold import reading_of_account_left
        return reading_of_account_left(Path(workspace), status, env=env, now=now, record=record)
    except Exception:  # noqa: BLE001
        return False


def _just_moved(workspace, now: float, env=None, record: Optional[dict] = None) -> bool:
    try:
        from core_limit_hold import just_moved
        return just_moved(Path(workspace), env=env, now=now, record=record)
    except Exception:  # noqa: BLE001
        return False


def _core_running(workspace) -> Optional[str]:
    try:
        from core_limit_hold import account_in_use
        return account_in_use(Path(workspace))
    except Exception:  # noqa: BLE001
        return None


def history_path(workspace) -> Path:
    return Path(workspace) / "logs" / HISTORY_FILE


def _pair(win: Any) -> Optional[list]:
    return [win[0], int(win[1])] if win else None


def _held_windows(entry: Any) -> dict:
    entry = entry if isinstance(entry, dict) else {}
    out = {}
    for _key, short in WINDOWS:
        used, reset = _number(entry.get(f"utilization_{short}")), _parse_iso(entry.get(f"resets_at_{short}"))
        if used is not None and reset is not None:
            out[short] = [round(used * 100.0, 4), int(reset)]
    return out


def append_history(workspace, line: dict) -> None:
    """Append one decision line to the capped history (one rotation, `.1`). Never raises, never waits:
    a held lock skips the line."""
    try:
        from file_lock import try_lock_fd, unlock_fd
        path = history_path(workspace)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path.with_name(path.name + ".lock")), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if not try_lock_fd(fd):
                return
            try:
                if path.exists() and path.stat().st_size >= MAX_HISTORY_BYTES:
                    os.replace(path, path.with_name(path.name + ".1"))
                out = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
                with os.fdopen(out, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(line, sort_keys=True) + "\n")
            finally:
                unlock_fd(fd)
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001
        pass


def record_statusline(workspace, status: Any, now: Optional[float] = None,
                      config_dir: Optional[str] = None, core_dir: Optional[str] = None, env=None) -> bool:
    """Record one status line observation under the session's account; True when written. Each
    observation with `rate_limits` adds one history line with the decision and its reason.
    `config_dir` defaults to the session's CLAUDE_CONFIG_DIR, `core_dir` to the core's, `env` to os.environ."""
    windows = windows_from_statusline(status)
    if windows is None:
        return False
    at = time.time() if now is None else now
    seat, in_use, snap = _tracked(workspace, env)
    line = {"at": iso(at), "seat": seat, "model": _model(status) or None,
            "offered": {s: _pair(windows.get(s)) for _k, s in WINDOWS if s in windows}}

    def done(reason: Optional[str], written: bool = False) -> bool:
        append_history(workspace, {**line, "decision": "written" if written else "refused", "reason": reason})
        return written

    if seat is None:
        return done("not the core or a pool worker")
    if in_use is None:
        return done("account not tracked")
    change = _account_change(workspace, env, snap)
    if _between_accounts(change):
        return done("between accounts")
    if _of_account_left(workspace, status, now, env, snap):  # a late answer to a request sent before the move
        return done("a reading of the account left")
    seen = observed_at(status, at)
    if seen is None:
        return done("no reply time")
    key, is_core, bound, identity = _who(workspace, config_dir, core_dir, change,
                                         in_use if seat == "core" else None)
    line.update(account=key[-4:], replied_at=iso(seen))
    if key != in_use:
        return done("not the account in use")
    why: dict = {}

    def build(entry):
        line["before"] = _held_windows(entry)
        why["reason"] = statusline_refusal(entry, windows, seen)
        return None if why["reason"] else record_from_statusline(entry, status, seen, now, bound=bound)

    written = _update(workspace, lambda prev: route(prev, key, is_core, build, bound, identity), LOCK_WAIT_S)
    return done(why.get("reason") or (None if written else "record busy"), written)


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
                      config_dir: Optional[str] = None, core_dir: Optional[str] = None, env=None) -> bool:
    """Record one StopFailure `rate_limit` under the session's account; True when written. Not written by
    a session that is not the core or a pool worker, while the session is between accounts, nor just
    after its move: the request may be the old account's."""
    at = time.time() if now is None else now
    seat, in_use, snap = _tracked(workspace, env)
    if seat is None or in_use is None:
        return False
    change = _account_change(workspace, env, snap)
    if _between_accounts(change) or _just_moved(workspace, at, env, snap):
        return False
    key, is_core, bound, identity = _who(workspace, config_dir, core_dir, change, in_use if seat == "core" else None)
    if key != in_use:
        return False
    return _update(workspace, lambda prev: route(
        prev, key, is_core, lambda e: record_with_rate_limit(e, at, detail), bound, identity), 2.0)
