#!/usr/bin/env python3
"""One writer of `state/quota-state.json` from Claude Code's own reports, for logins
without the credential proxy: the status line's `rate_limits` and the StopFailure
hook's `error: "rate_limit"`. The record has the proxy's shape (`quotaStateFromHeaders`,
pinned by tests/fixtures/quota-record-shape.parity.json), headers synthesized.

Contract: atomic replace by an owner-only (0600) file; an observation older than `last_checked` is dropped;
`recent_rejections` and `credential_state*` carry across; no usable `rate_limits`,
no write; the lock is waited on briefly, then the observation is skipped.

A status line reading is dated by the session's last API reply (the newest served turn in the tail of its
transcript or of its subagents'), never by the transcript's last change: the status line re-renders the
last numbers it holds. A transcript with no reply in reach dates nothing, and nothing is written; a session
with no transcript is dated now. An entry holding a window a reply dated says so (`dated_by`), and
`reply_dated` keeps each such window's last reply-dated figure, its reset and that reply's time. A lower
percentage is refused against it while that same window is still open: usage only grows within a window.
Only that window is refused: it keeps its stored figure and, in `checked_at`, the time that was read; a
newer one read beside it is recorded and moves `last_checked`. A standing rejection stays then: nothing the
status line reports names the window a request was rejected for.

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

import contextlib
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
DATED_BY, DATED_BY_REPLY, REPLY_DATED = "dated_by", "reply", "reply_dated"
CHECKED_AT = "checked_at"  # {window: when it was read}, only for one older than `last_checked`
MAX_SUBAGENT_TRANSCRIPTS = 4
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
SCOPED_KEPT = "weekly_scoped_kept"
SESSION_KEPT = "session_kept"
KEEP_LANE_S = 7 * 86400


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


def _kept_lanes(held: dict, lanes: dict, at: float) -> list:
    """The held lanes of models the new report has no usable line for, each with its own `read_at`, while
    their window is open: a missing line is no reading. None from a report of another account."""
    week = lanes.get("weekly_all")
    if report_of_another_account(held, week.get("resets_at") if isinstance(week, dict) else None, at):
        return []
    seen, out = {r["model"] for r in lanes["weekly_scoped"]}, []
    for rows, read_at in ((held.get("weekly_scoped"), held.get("read_at")), (held.get(SCOPED_KEPT), None)):
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("model"), str) or row["model"] in seen:
                continue
            read, reset = _parse_iso(read_at or row.get("read_at")), _parse_iso(row.get("resets_at"))
            if read is None or at - read > KEEP_LANE_S or (reset is not None and reset <= at):
                continue
            seen.add(row["model"])
            out.append({**row, "read_at": iso(read)})
    return out[:MAX_SCOPED_LANES]


def model_row_missing(workspace, key: str, report: Any) -> bool:
    """Whether a usable `report` had no usable model line, or lacked one for a model account `key` still
    has a lane of."""
    lanes = lanes_from_usage_report(report)
    if not lanes or not lanes["weekly_scoped"]:
        return True
    from workspace_default import status_read_path
    try:
        data = json.loads(status_read_path("quota-state.json", Path(workspace)).read_text(encoding="utf-8"))
        entry = data if data.get("account") == key else data["accounts"][key]
        return bool(entry[USAGE_REPORT].get(SCOPED_KEPT))
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return False


def _last_used_up_row(held: dict, lanes: dict) -> Optional[dict]:
    """The last 5-hour row a report showed used up, with when it was read, while the new report's row is not used up."""
    new = lanes.get("session")
    if isinstance(new, dict) and (_number(new.get("used_pct")) or 0) >= 100:
        return None
    row = held.get("session")
    if isinstance(row, dict) and (_number(row.get("used_pct")) or 0) >= 100:
        return {**row, "read_at": held.get("read_at")}
    kept = held.get(SESSION_KEPT)
    return kept if isinstance(kept, dict) else None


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
    kept = _kept_lanes(held, lanes, observed_at)
    last = _last_used_up_row(held, lanes)
    state = {**prev, USAGE_REPORT: {**lanes, **({SCOPED_KEPT: kept} if kept else {}), **({SESSION_KEPT: last} if last else {}),
                                    "read_at": iso(observed_at),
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


def _stored_windows(rec: dict) -> dict:
    """{"5h": (used 0-100, resets_at epoch), ...} for each window an entry holds whole."""
    found = {s: (_number(rec.get(f"utilization_{s}")), _parse_iso(rec.get(f"resets_at_{s}"))) for _k, s in WINDOWS}
    return {s: (used * 100.0, reset) for s, (used, reset) in found.items() if used is not None and reset is not None}


def _reply_dated(rec: dict, observed: float) -> dict:
    """{window: its `reply_dated` item} for those the entry holds, still open at `observed`; {} for one that
    records none (one written before the field: how its windows were dated is unknown)."""
    items = rec.get(REPLY_DATED) if rec.get(DATED_BY) == DATED_BY_REPLY else None
    stored = _stored_windows(rec)
    return {s: i for s, i in items.items() if s in stored and isinstance(i, dict)
            and _number(i.get("utilization")) is not None
            and (_parse_iso(i.get("resets_at")) or 0) > observed} if isinstance(items, dict) else {}


def lower_in_open_window(prev: dict, windows: dict, observed: float) -> set:
    """The windows a reading shows less used than the last figure a reply dated for the same window
    (resets within RESET_SLACK_S) while it is still open. A window with another reset is another
    window and says nothing here, one the provider reset early included."""
    from core_limit_hold import RESET_SLACK_S
    dated = _reply_dated(prev, observed)
    return {s for s, (used, reset) in windows.items() if s in dated
            and abs(reset - _parse_iso(dated[s]["resets_at"])) <= RESET_SLACK_S
            and float(_fraction(used)) < dated[s]["utilization"]}


def _newer_windows(prev: dict, windows: dict, observed: float) -> dict:
    """The `windows` that are news whatever was read beside them: open, and ending later than the
    stored one or more used than it. Anything else may be as old as the refused window."""
    from core_limit_hold import RESET_SLACK_S
    stored, out = _stored_windows(prev), {}
    for s, (used, reset) in windows.items():
        held, ends = stored.get(s, (None, None))
        if reset > observed and (held is None or reset > ends + RESET_SLACK_S or (
                abs(reset - ends) <= RESET_SLACK_S and float(_fraction(used)) > float(_fraction(held)))):
            out[s] = (used, reset)
    return out


def record_from_statusline(prev: Any, status: Any, observed_at: float, now: Optional[float] = None,
                           bound: bool = True, by_reply: bool = False) -> Optional[dict]:
    """The record one status line observation writes, or None for no write (no usable `rate_limits`,
    older than the record on disk, or a window refused by lower_in_open_window with no newer one beside it).
    `by_reply`: `observed_at` is a reply's time."""
    prev = prev if isinstance(prev, dict) else {}
    windows = windows_from_statusline(status)
    if windows is None:
        return None
    checked = _parse_iso(prev.get("last_checked"))
    if checked is not None and observed_at < checked:
        return None
    refused, read, kept = lower_in_open_window(prev, windows, observed_at), windows, {}
    if refused:
        read = _newer_windows(prev, {s: w for s, w in windows.items() if s not in refused}, observed_at)
        kept = {s: w for s, w in _stored_windows(prev).items() if s in refused}
        if not read:
            return None
        windows = {**kept, **read}
    held = _rejection_holds(prev, windows, observed_at, bound) or (bool(kept) and rejected_at(prev) is not None)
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
    if kept:
        before = prev[CHECKED_AT] if isinstance(prev.get(CHECKED_AT), dict) else {}
        state[CHECKED_AT] = {s: before.get(s) or prev.get("last_checked") for s in kept}
    dated = {s: i for s, i in _reply_dated(prev, observed_at).items() if s in windows}
    if by_reply:
        dated.update({s: {"utilization": state[f"utilization_{s}"], "resets_at": state[f"resets_at_{s}"], "at": at}
                      for s in read})
    if dated:
        state[DATED_BY], state[REPLY_DATED] = DATED_BY_REPLY, dated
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
    from core_limit_hold import TRANSCRIPT_TAIL_BYTES, _served_turn, _transcript_tail
    for line in reversed(_transcript_tail(path, path.stat().st_size, TRANSCRIPT_TAIL_BYTES)):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and _served_turn(entry):
            at = _parse_iso(entry.get("timestamp"))
            if at is not None:
                return at
    return None


def replied_at(transcript: Path) -> Optional[float]:
    """The session's newest API reply, in its transcript or its subagents' (one process holds one set
    of numbers); None when none is in reach. Raises FileNotFoundError when there is no transcript."""
    found = [_last_reply(transcript)]
    try:
        subs = sorted((transcript.with_suffix("") / "subagents").glob("agent-*.jsonl"),
                      key=lambda p: p.stat().st_mtime, reverse=True)[:MAX_SUBAGENT_TRANSCRIPTS]
        for sub in subs:
            found.append(_last_reply(sub))
    except OSError:
        pass
    return max((at for at in found if at is not None), default=None)


def _observed(status: Any, now: Optional[float] = None) -> tuple:
    """(when the numbers were last current, whether a reply dates them); (None, False) when the
    session's transcript is there and names no reply, or cannot be read. With no transcript, now."""
    now = time.time() if now is None else now
    path = status.get("transcript_path") if isinstance(status, dict) else None
    if not isinstance(path, str) or not path:
        return now, False
    try:
        at = replied_at(Path(path))
    except FileNotFoundError:
        return now, False
    except OSError:
        return None, False
    return (None, False) if at is None else (min(now, at), True)


def observed_at(status: Any, now: Optional[float] = None) -> Optional[float]:
    """When the numbers were last current (_observed): the session's last API reply. Not the
    transcript's last change, which queued messages, hooks and titles move with no reply."""
    return _observed(status, now)[0]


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


def _decision(workspace, status: Any = None, now: Optional[float] = None) -> tuple:
    """core_limit_hold.filing_decision for this session; its HOLD when that cannot be read."""
    try:
        from core_limit_hold import filing_decision
        return filing_decision(Path(workspace), status, now=now)
    except Exception:  # noqa: BLE001
        return ("hold",)


def _filed_as_decided(workspace, decision: tuple, key: str, status: Any, now: Optional[float], build):
    """`build` for the write under the record's lock, only if the decision made before it still stands:
    made again there it is the same, and the key the write goes under is the account it was bound to.
    Anything else files nothing."""
    def checked(prev):
        if decision[0] != "file" or (decision[1] is not None and key != decision[1]):
            return None
        return build(prev) if _decision(workspace, status, now) == decision else None
    return checked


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


def seat_read():
    """One resolution of the core's launch seat for a whole reading or write (core_limit_hold.seat_read)."""
    try:
        from core_limit_hold import seat_read as held
        return held()
    except Exception:  # noqa: BLE001 -- each call then resolves on its own
        return contextlib.nullcontext()


def record_statusline(workspace, status: Any, now: Optional[float] = None,
                      config_dir: Optional[str] = None, core_dir: Optional[str] = None) -> bool:
    """Record one status line observation under the session's account; True when written.
    `config_dir` defaults to the session's CLAUDE_CONFIG_DIR, `core_dir` to the core's."""
    with seat_read():
        return _record_statusline(workspace, status, now, config_dir, core_dir)


def _record_statusline(workspace, status: Any, now: Optional[float], config_dir: Optional[str],
                       core_dir: Optional[str]) -> bool:
    change = _account_change(workspace)
    if windows_from_statusline(status) is None or _between_accounts(change):
        return False
    decision = _decision(workspace, status, now)
    if decision[0] != "file":
        return False
    kept = {k: v for k, v in status["rate_limits"].items() if k not in decision[3]}
    filed = {**status, "rate_limits": kept}
    if windows_from_statusline(filed) is None:
        return False
    seen, by_reply = _observed(status, now)
    if seen is None:
        return False
    key, is_core, bound, identity = _who(workspace, config_dir, core_dir, change)
    return _update(workspace, _filed_as_decided(workspace, decision, key, status, now, lambda prev: route(
        prev, key, is_core,
        lambda e: record_from_statusline(e, filed, seen, now, bound=bound, by_reply=by_reply),
        bound, identity)), LOCK_WAIT_S)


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
    # Checked again under the lock: a sign-in change between the check above and the write files nothing.
    return _update(workspace, lambda prev: None if session_off_its_folder(workspace) or _who(
        workspace, config_dir, core_dir, None)[0] != key else route(
        prev, key, is_core, lambda e: record_from_usage_report(e, lanes, at, stale_after_s),
        bound, identity), LOCK_WAIT_S)


def record_rate_limit(workspace, now: Optional[float] = None, detail: str = "",
                      config_dir: Optional[str] = None, core_dir: Optional[str] = None) -> bool:
    """Record one StopFailure `rate_limit` under the session's account; True when written. Not written
    once the session's folder has changed its sign-in under it (core_limit_hold.filing_decision), until
    the session is launched again: a failure names no request, so it may be the old account's."""
    at = time.time() if now is None else now
    change = _account_change(workspace)
    decision = _decision(workspace, None, at)
    if change is UNREAD or decision[0] != "file":
        return False
    held = change if change and not _between_accounts(change) else None
    key, is_core, bound, identity = _who(workspace, config_dir, core_dir, held)
    return _update(workspace, _filed_as_decided(workspace, decision, key, None, at, lambda prev: route(
        prev, key, is_core, lambda e: record_with_rate_limit(e, at, detail), bound, identity)), 2.0)
