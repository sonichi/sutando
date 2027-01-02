#!/usr/bin/env python3
"""Hold the core's relaunch while its provider refuses it for a limit.

A core that dies on a usage limit, rate limit or quota comes straight back to
the same refusal, so a supervisor that revives it on sight loops. This module
is the one decision. It reads two records of the refusal: the provider's, which
the credential proxy keeps in `state/quota-state.json`, and the CLI's own last
API error, from the core's session transcript. From them it classifies a limit,
records a hold in `state/core-limit-hold.json`, and mirrors the reason into
`core-status.json`. The hold lasts until the reset time the provider or the CLI
gave, else a bounded backoff; a usage limit with no reset to read is tried again every
5 minutes, one incident and one DM for the whole pause. A usage limit is also identified
in the record, for the app to show: `window` (`five_hour` or `seven_day`), `all_models`
(whether every model is covered) and `reset_at`, beside the `account` digest; `reason`
says the same in words.

Evidence never re-arms a hold it already caused, so the try after a hold always
happens: a cleared limit resumes on its own, and a limit that is still there
leaves fresh evidence and a longer hold. A crash with no limit evidence is
never held, so it is revived as before.

    core_limit_hold.py gate [--cwd DIR]   exit 0: launch; exit 75: held, reason on stdout
    core_limit_hold.py status             the hold record, if any
    core_limit_hold.py held               exit 0 and the reason while a hold is in force, else 1
    core_limit_hold.py clear              lift the hold now (the next revive launches)

A hold also records a digest of the account it was observed under; a launch under a different
account is not held by it, so signing in to an account with quota resumes at once. Every launch
passes this gate and leaves its account on record even when nothing is held (status "none"), so
the next launch can tell a switch: evidence older than the gate's first sight of an account is
not that account's. Without that record, a limit hit by one account followed by a sign-in to
another before the next launch was pinned on the new account.

While a hold is in force the gate also acts on the owner's bare replies to the notice,
"switch to <model>" and "retry now", since nothing else reads the inbox with the core down.
A core that stays alive at a limit screen never reaches the gate, so the supervisor monitor
records the hold from that screen (`hold_while_wedged`) and acts on the same replies by
restarting the core from outside it (`relaunch_core`); the hold lifts once the screen is gone.
A worker seat's monitor does the same for its seat, given the restart its pool injects: the
seat's hold is its own record (`seat`), and a reply reaches the seat whose notice it quotes.
Tasks that arrive during a hold are listed in its record (`held_tasks`), so the orphan check
on the next boot leaves them for the core; each hold incident sends its own notice. Given the
desktop's card presenter (`gate --card-entry`), that notice also presents the core-model card.
A hold binds only launches on the model family and account it was seen under (`binding_hold`).

A 429 whose own response reports the account's limits all allowed is a throttle, not a limit:
it holds nothing unless its text names a usage limit or a time to retry. The CLI's
"(not your usage limit)" error is the same case, read from the transcript.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import json
import math
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cli_wedge  # noqa: E402
from host_bash import bash_exe  # noqa: E402
from file_lock import locked_file  # noqa: E402
import quota_availability as qa  # noqa: E402
from claude_account import account_digest, account_fingerprint, oauth_account  # noqa: E402,F401

from workspace_default import resolve_workspace, status_read_path, write_status  # noqa: E402

HOLD_FILE = "core-limit-hold.json"
HOLD_EXIT = 75  # EX_TEMPFAIL: not a failure, try again later
EVIDENCE_WINDOW_S = 15 * 60
BACKOFF_BASE_S = 5 * 60
BACKOFF_CAP_S = 60 * 60
RESET_GRACE_S = 60
MAX_RESET_WAIT_S = 8 * 24 * 3600
JUST_PASSED_S = 3600
STRIKE_MEMORY_S = 2 * BACKOFF_CAP_S
HELD_TASKS_MAX = 256
# A pause with no reset to read keeps its card this long, renewed by the try it would lapse in.
CARD_RENEW_S = 30 * 60
CLOCK_SKEW_S = 30
# A banner states its reset to the hour ("resets 3pm", "resets in 3h"); two resets this close are one.
SAME_RESET_S = 60 * 60
# A rate limit's reset more than a day out is honored for 6 hours, then one launch re-reads the provider.
LONG_RESET_S = 24 * 3600
LONG_RESET_RECHECK_S = 6 * 3600
TRANSCRIPT_TAIL_BYTES = 256 * 1024
# How far back a limit failure's chain to its turn's prompt is followed, in at most these steps;
# a turn that reaches further back stays untied. No call reads more than the last step.
TURN_SCAN_STEPS = (TRANSCRIPT_TAIL_BYTES, 2 * 1024 * 1024, 16 * 1024 * 1024)


def _transcript_tail(path: Path, size: int, span: int) -> list:
    """The lines of the last `span` bytes of the first `size` bytes of `path`: the file as it stood when
    its size was taken. What is appended after that is never read, however long the read takes."""
    start = max(0, size - span)
    with open(path, "rb") as fh:
        fh.seek(start)
        return fh.read(size - start).decode("utf-8", "replace").splitlines()
# The 429's own headers land a moment after it; only a later response says the provider served.
SERVED_SLACK_S = 5
PANE_SOURCE = "cli-pane"
# The old limit screen outlives an owner's action by a restart's length; it must not re-arm.
REARM_GRACE_S = 180
RELAUNCH_TIMEOUT_S = 300
# A live seat's monitor sees a reply within seconds; one older than this waited out a dead monitor.
REPLY_TTL_S = 10 * 60
AUDIT_LOG = "core-limit-actions.jsonl"
# Every reply ever acted on, across incidents and seats: a replayed message never acts again.
ACTED_FILE = "core-limit-acted.json"
ACTED_MAX = 1024

_CLI_LIMIT = tuple(rx for name, rx in cli_wedge.ABNORMAL_PATTERNS
                   if name in cli_wedge.PROVIDER_LIMIT_PATTERNS)
# The window-named banner ("5-hour limit reached"), a per-model cap ("You've reached your Fable
# limit."), and the API's own words for a refusal.
_USAGE_EXTRA = re.compile(r"\b\d+-hour limit (?:reached|exceeded|hit)\b|\bquota\b.{0,20}\b(?:exceeded|exhausted)\b"
                          r"|\binsufficient_quota\b", re.I)
# Claude Code's /rate-limit-options menu, which only a plan's usage limit opens; its command name alone
# would read as a rate limit when the "You've hit your ... limit" line above has scrolled away.
_LIMIT_MENU = re.compile(r"\bwait for (?:the |your )?(?:session |usage |weekly )?limit to reset\b"
                         r"|\bswitch to usage credits\b", re.I)
_NAMED_CAP = re.compile(r"\breached your ([A-Za-z][\w.-]{0,24}) limit\b", re.I)
# The usage window a banner names; the CLI calls its 5-hour window the session.
_WINDOW_WORD = re.compile(r"\b(5-hour|session|weekly) limit\b", re.I)
_MODEL_WEEKLY = re.compile(r"\b(opus|sonnet|haiku|fable)\b[^.\n]{0,16}\bweekly limit\b", re.I)
FIVE_HOUR, SEVEN_DAY = "five_hour", "seven_day"
# The provider's account-wide windows; any other window is one model's own lane.
_ACCOUNT_WINDOWS = {"5h": FIVE_HOUR, "7d": SEVEN_DAY}
# The CLI's words for a 429 the account's quota did not cause: the server is throttling.
_NOT_A_LIMIT = re.compile(r"\bnot your usage limit\b", re.I)
# A 429 counts only as a status (API Error, HTTP, a status field), never as a number in a URL or id.
_RATE = re.compile(r"\brate_limit_error\b|\brate[ -]?limit(?:ed)?\b|\btoo many requests\b"
                   r"|\b(?:API ?Error|HTTP(?:/[\d.]+)?|status(?:_?code)?)\"?\s*[:=]?\s*429\b", re.I)

_RESET_EPOCH = re.compile(r"\|(\d{10})\b")
# "resets 3pm" / "resets Nov 28 at 1pm", and the limit menu's "continue automatically at Nov 28 at 1pm".
_RESET_CLOCK = re.compile(r"\b(?:resets?|continue automatically)\s+(?:at\s+|on\s+)?(?:([A-Z][a-z]{2})[a-z]*\.?\s+(\d{1,2}),?\s+(?:at\s+)?)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b(?:\s*\(([A-Za-z_]+(?:/[A-Za-z0-9_+-]+)*)\))?", re.I)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_RESET_IN = re.compile(r"\bresets?\s+in\s+(\d+)\s*(h|hours?|m|mins?|minutes?)\b", re.I)
_RETRY_AFTER = re.compile(r"\bretry[- ]after\D{0,3}(\d+)\b", re.I)


@dataclass(frozen=True)
class Limit:
    """One observed refusal: `kind` usage-limit or rate-limit, `at` when it was seen,
    `reset_at` when the provider or CLI said it lifts, `source` which record said so.
    `window` is the usage window that ran out (`five_hour`, `seven_day`) and `all_models`
    whether it covers every model; each None when the evidence does not say."""
    kind: str
    at: float
    reset_at: Optional[float]
    model: Optional[str]
    source: str
    window: Optional[str] = None
    all_models: Optional[bool] = None


def _zone(name: Optional[str]):
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 -- an unknown zone reads as local time
        return None


def parse_reset(text: str, at: float) -> Optional[float]:
    """The lift time a refusal message states, as epoch seconds, else None. It lies after `at`, or, for a
    clock time with no date, less than JUST_PASSED_S before it: a screen outlives the reset it names."""
    m = _RESET_EPOCH.search(text)
    if m:
        return float(m.group(1))
    m = _RESET_CLOCK.search(text)
    if m:
        month, day, hour, minute, ampm, zone = m.groups()
        hour = int(hour) % 12 + (12 if ampm.lower() == "pm" else 0)
        tz = _zone(zone)
        base = datetime.fromtimestamp(at, tz) if tz else datetime.fromtimestamp(at)
        when = base.replace(hour=hour, minute=int(minute or 0), second=0, microsecond=0)
        if month:
            try:
                when = when.replace(month=_MONTHS.index(month.lower()) + 1, day=int(day))
            except ValueError:
                return None
            if when.timestamp() <= at:
                when = when.replace(year=when.year + 1)
        elif at - when.timestamp() >= JUST_PASSED_S:
            when += timedelta(days=1)  # an hour off across a DST change; the grace absorbs it
        elif at - (when - timedelta(days=1)).timestamp() < JUST_PASSED_S:
            when -= timedelta(days=1)  # read after midnight: last night's
        return when.timestamp()
    m = _RESET_IN.search(text)
    if m:
        unit = 3600 if m.group(2).lower().startswith("h") else 60
        return at + int(m.group(1)) * unit
    m = _RETRY_AFTER.search(text)
    if m:
        return at + int(m.group(1))
    return None


def classify_text(text: str, at: float, model: Optional[str] = None,
                  source: str = "cli-transcript") -> Optional[Limit]:
    """A provider limit named by refusal text, or None for any other error."""
    if not text or _NOT_A_LIMIT.search(text):
        return None
    named = _NAMED_CAP.search(text)
    family = qa._model_family(named.group(1).lower()) if named else None
    if family:
        # The banner names the capped model; an earlier turn may have run another one.
        model = family
    if named or any(rx.search(text) for rx in _CLI_LIMIT) or _USAGE_EXTRA.search(text) or _LIMIT_MENU.search(text):
        kind = "usage-limit"
    elif _RATE.search(text):
        kind = "rate-limit"
    else:
        return None
    window, all_models = _text_scope(text, bool(family)) if kind == "usage-limit" else (None, None)
    return Limit(kind, at, parse_reset(text, at), model, source, window, all_models)


def _text_scope(text: str, named: bool) -> tuple:
    """(window, all_models) as a usage-limit banner words them. A banner that names a model
    ("Opus weekly limit reached", "reached your Fable limit") is that model's own cap."""
    word = _WINDOW_WORD.search(text)
    window = None if not word else SEVEN_DAY if word.group(1).lower() == "weekly" else FIVE_HOUR
    if named or _MODEL_WEEKLY.search(text):
        return window, False
    return window, (True if window else None)


def _ahead(value, now: float) -> Optional[float]:
    try:
        when = float(value)
    except (TypeError, ValueError):
        return None
    return when if when > now else None


def _record_limit(headers: dict, now: float) -> tuple:
    """(reset, window, all_models) of a rejected record. While an account-wide window has run out,
    no model helps: it names the limit, with its own reset. Else the window that lifts last does,
    with the latest reset still ahead.
    A window ran out when the provider says so (its own `-status`); in a record that carries no
    window status (the status line's, src/quota_record.py), when it is fully used."""
    prefix = "anthropic-ratelimit-unified-"
    windows = qa.limit_windows(headers)
    stated = any(status is not None for _used, status in windows.values())
    spent = {}
    for name, (used, status) in windows.items():
        if not (status == "rejected" if stated else used is not None and used >= 1.0):
            continue
        when = _ahead(headers.get(f"{prefix}{name}-reset"), float("-inf"))
        if when is not None and when <= now:
            continue  # the window has renewed since that reading, so it says nothing now
        spent[name] = when
    ahead = [when for when in spent.values() if when is not None]
    if headers.get(f"{prefix}status") == "rejected":
        ahead.append(_ahead(headers.get(f"{prefix}reset"), now))
    ahead = [when for when in ahead if when is not None]
    reset = max(ahead) if ahead else None
    if not spent:
        return reset, None, None
    wide = [name for name in spent if name in _ACCOUNT_WINDOWS]
    if wide:
        # A model's own window lifting later is the next hold's: the try at this reset finds it.
        last = max(wide, key=lambda name: spent[name] or 0)
        own = spent[last] if spent[last] is not None else (reset if len(wide) == len(spent) else None)
        return own, _ACCOUNT_WINDOWS[last], True
    last = max(spent, key=lambda name: spent[name] or 0)
    return reset, (SEVEN_DAY if last.startswith("7d") else None), False


def _account_record(payload, account: Optional[str]) -> Optional[dict]:
    """The quota record when it speaks for `account` (a digest), else None; with no account known,
    an unlabeled record."""
    if account and isinstance(payload, dict) and payload.get("source") == qa.STATUSLINE_SOURCE:
        return payload if qa.from_statusline(payload, account) else None
    return qa.record_for_account(payload, account)


def _numbers(record) -> dict:
    """Each window's utilization and reset in a record: they move only when the provider answers."""
    headers = record.get("headers") if isinstance(record, dict) else None
    if not isinstance(headers, dict):
        return {}
    return {k: v for k, v in headers.items() if k.endswith(("-utilization", "-reset"))}


def _served_after(payload, hold: dict, account: Optional[str]) -> bool:
    """Whether the account's record shows the provider serving since the hold's release: numbers moved
    from the ones it held then, read after the release and after every 429 since, not refused, with every
    window under its limit. A newer reading time alone is no proof: the transcript or the clock sets it."""
    record = _account_record(payload, account)
    before, since = hold.get("released_numbers"), hold["released_at"]
    if not record or not before or _numbers(record) == before:
        return False
    checked = qa.observed_at(record)
    refusals = [qa._parse_when(r.get("ts")) for r in qa.record_rejections(record) if r.get("status") == 429]
    last = max([since] + [at for at in refusals if at is not None and at >= since])
    headers = record.get("headers") if isinstance(record.get("headers"), dict) else {}
    windows = qa.limit_windows(headers).values()
    return checked is not None and checked > last + SERVED_SLACK_S and qa.classify_limit_state(record) != "rejected" \
        and bool(windows) and all(used is not None and used < 1 for used, _status in windows)


def _awaiting_resume(hold: Optional[dict], now: float) -> bool:
    """Whether a release let the core out so recently that its next refusal could be the same pause's
    next try, unless the provider serves it first (then `resumed_at` is set)."""
    released = (hold or {}).get("released_at")
    return bool(hold and hold.get("status") == "released" and not hold.get("resumed_at")
                and isinstance(released, (int, float)) and 0 <= now - released < BACKOFF_BASE_S)


def record_evidence(payload, now: float, account: Optional[str] = None) -> Optional[Limit]:
    """A recent 429 in the proxy's record, unless the provider served since then.
    With the seat's `account` digest known, only a record labeled with it is evidence."""
    payload = _account_record(payload, account)
    if payload is None:
        return None
    newest = None
    for rej in qa.record_rejections(payload):
        if rej.get("status") != 429:
            continue
        at = qa._parse_when(rej.get("ts"))
        if at is None or not (0 <= now - at <= EVIDENCE_WINDOW_S):
            continue
        if newest is None or at > newest[0]:
            newest = (at, rej)
    if newest is None:
        return None
    at, rej = newest
    state = qa.classify_limit_state(payload)
    checked = qa.observed_at(payload)
    if state != "rejected" and checked is not None and checked > at + SERVED_SLACK_S:
        return None
    headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
    model = qa._norm_model(rej.get("model")) or qa.record_model(payload)
    found = classify_text(str(rej.get("snippet") or ""), at, model, "provider-record")
    if state != "rejected" and _own_headers_allowed(rej) and not (
            found and (found.kind == "usage-limit" or (found.reset_at or 0) > now)):
        return None  # a throttle on an account with quota; the CLI retries it itself
    kind = "usage-limit" if state == "rejected" else (found.kind if found else "rate-limit")
    reset, window, all_models = _record_limit(headers, now) if state == "rejected" else (None, None, None)
    if reset is None and found is not None and found.reset_at and found.reset_at > now:
        reset = found.reset_at
    if window is None and all_models is None and found is not None and kind == "usage-limit":
        window, all_models = found.window, found.all_models
    return Limit(kind, at, reset, model, "provider-record", window, all_models)


def _own_headers_allowed(rej: dict) -> bool:
    """Whether the 429's own response, as the proxy recorded it with the rejection, reported
    every limit allowed. Absent or status-less headers say nothing, so the old backoff applies."""
    own = rej.get("limit_headers")
    if not isinstance(own, dict):
        return False
    own = {k: str(v).strip().lower() for k, v in own.items()}
    if own.get("anthropic-ratelimit-unified-status") not in qa.OVERAGE_OK:
        return False  # absent or unrecognised: fail closed
    return qa.classify_limit_state({"headers": own}) == "allowed"


def _entry_text(entry: dict) -> str:
    msg = entry.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return content
    parts = [c.get("text", "") for c in content if isinstance(c, dict)] if isinstance(content, list) else []
    return " ".join(p for p in parts if isinstance(p, str))


def transcript_evidence(projects_dir: Optional[Path], now: float) -> Optional[Limit]:
    """The CLI's own last API error in the core's newest transcript, when it names a limit."""
    if projects_dir is None or not projects_dir.is_dir():
        return None
    try:
        files = sorted(projects_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
    except OSError:
        return None
    for path in files:
        try:
            if now - path.stat().st_mtime > EVIDENCE_WINDOW_S:
                continue
            with open(path, "rb") as fh:
                fh.seek(max(0, path.stat().st_size - TRANSCRIPT_TAIL_BYTES))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        entries = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
        for i in range(len(entries) - 1, -1, -1):
            entry = entries[i]
            if _served_turn(entry) is not None:
                return None  # the provider served a turn after any error: served-since
            if not entry.get("isApiErrorMessage"):
                continue
            at = qa._parse_when(entry.get("timestamp"))
            if at is None or not (0 <= now - at <= EVIDENCE_WINDOW_S):
                break
            model = next((m for m in map(_served_turn, reversed(entries[:i])) if m), None)
            return classify_text(_entry_text(entry), at, model)
    return None


def _served_turn(entry: dict) -> Optional[str]:
    """The model of a real assistant turn the provider served, else None. The CLI writes its
    own errors as assistant entries with the model `<synthetic>`; those are not served turns."""
    msg = entry.get("message")
    if entry.get("type") != "assistant" or entry.get("isApiErrorMessage") or not isinstance(msg, dict):
        return None
    model = qa._norm_model(msg.get("model"))
    return model if model and model != "<synthetic>" else None


# ---- the hold record ----------------------------------------------------------

_WORKER_SESSION = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def _seat_file(base: str, seat: Optional[str] = None) -> str:
    """`base` for the core, or a worker seat's own copy of it, named by its tmux session."""
    if not seat:
        return base
    if not _WORKER_SESSION.fullmatch(seat):
        raise ValueError(f"not a seat session name: {seat!r}")
    return f"{base[:-len('.json')]}.{seat}.json"


def _hold_file(seat: Optional[str] = None) -> str:
    """The core's record, or a worker seat's own, named by its tmux session."""
    return _seat_file(HOLD_FILE, seat)


def read_hold(workspace: Path, seat: Optional[str] = None) -> Optional[dict]:
    try:
        data = json.loads(status_read_path(_hold_file(seat), Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    # A hold an earlier version wrote can keep a reset the gate could not wait for when it was set.
    if data.get("reset_at") is not None and isinstance(data.get("set_at"), (int, float)) \
            and not _waitable(data["reset_at"], data["set_at"]):
        data["reset_at"] = None
    return data


def active_hold(workspace: Path, now: Optional[float] = None, seat: Optional[str] = None) -> Optional[dict]:
    """The hold in force right now, else None. Read-only."""
    hold = read_hold(workspace, seat)
    at = time.time() if now is None else now
    if hold and hold.get("status") == "held" and isinstance(hold.get("until"), (int, float)) and at < hold["until"]:
        return hold
    return None


# A window as the reason line words it; the app reads the line, so the words are fixed.
_WINDOW_NAMES = {FIVE_HOUR: "5-hour", SEVEN_DAY: "weekly"}


def _when(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(epoch))


def status_line(hold: dict) -> str:
    """The reason in the words a user reads instead of "Connecting"."""
    what = "usage limit" if hold.get("kind") == "usage-limit" else "rate limit"
    if hold.get("kind") == "usage-limit" and hold.get("window") in _WINDOW_NAMES:
        what = f"{_WINDOW_NAMES[hold['window']]} {what}"
    model = "all models" if hold.get("all_models") is True else hold.get("model") or "its model"
    if isinstance(hold.get("reset_at"), (int, float)):
        tail = f"resets {_when(hold['reset_at'])}"
    else:
        tail = f"retrying {_when(hold['until'])}" if isinstance(hold.get("until"), (int, float)) else "retrying later"
    return f"core paused: {what} on {model}, {tail}"


def _write_hold(workspace: Path, hold: dict, seat: Optional[str] = None) -> None:
    write_status(_hold_file(seat), hold, workspace=Path(workspace))


def _hold_guard(workspace: Path, seat: Optional[str] = None):
    """The write guard every read-then-write of a hold record takes."""
    return _state_lock(workspace, _hold_file(seat))


def _amend_hold(workspace: Path, seat: Optional[str], change: Callable[[dict], dict]) -> Optional[dict]:
    """`change` applied to the record as it stands now, under the guard: never to an earlier read of it,
    which would write back a status another writer has changed since."""
    with _hold_guard(workspace, seat):
        hold = read_hold(workspace, seat)
        if hold is None:
            return None
        hold = change(hold)
        _write_hold(workspace, hold, seat)
        return hold


# What tells one pause from another: a decision written since (newer evidence, another account) differs.
PAUSE_KEYS = ("started_at", "set_at", "evidence_at", "model", "account")


def same_pause(a: Optional[dict], b: Optional[dict]) -> bool:
    """Whether two reads of a hold record are the same pause."""
    return bool(a and b) and all(a.get(k) == b.get(k) for k in PAUSE_KEYS)


def _active_holds(workspace: Path, now: float) -> list:
    """Every hold in force, the core's and each seat's, as (seat, hold); the core's seat is None."""
    from workspace_default import status_path
    found = [(None, active_hold(workspace, now))]
    try:
        names = sorted(status_path(HOLD_FILE, Path(workspace)).parent.glob("core-limit-hold.*.json"))
    except OSError:
        names = []
    for path in names:
        seat = path.name[len("core-limit-hold."):-len(".json")]
        try:
            found.append((seat, active_hold(workspace, now, seat)))
        except ValueError:
            continue
    return [(seat, hold) for seat, hold in found if hold]


def _live_tasks(workspace: Path) -> list:
    try:
        return sorted(p.stem for p in (Path(workspace) / "tasks").glob("*.txt") if p.is_file())
    except OSError:
        return []


def _admit_arrivals(workspace: Path, hold: dict) -> dict:
    """The hold with every task that arrived since it opened added to `held_tasks`.
    Those wait for the core, so the next boot's orphan check must leave them."""
    before = set(hold.get("present_at_hold") or [])
    held = [t for t in hold.get("held_tasks") or [] if isinstance(t, str)]
    new = [t for t in _live_tasks(workspace) if t not in before and t not in held]
    return dict(hold, held_tasks=(held + new)[-HELD_TASKS_MAX:]) if new else hold


def held_task_ids(workspace: Path) -> frozenset:
    """Ids of the tasks the last hold took in; they wait for the core, never orphans. Read-only.

    Kept after release on purpose: the boot that follows a release runs the orphan check, and these
    tasks arrived during the hold, so the age rule alone would archive them unanswered. The core's
    watcher hands every file in tasks/ to the core on that boot; the next hold carries only the ids
    still live, so a stale id never outlives its task file."""
    hold = read_hold(workspace) or {}
    return frozenset(t for t in hold.get("held_tasks") or [] if isinstance(t, str))


def _mirror_core_status(workspace: Path, status: str, step: str, now: float) -> None:
    try:
        write_status("core-status.json", {"status": status, "step": step, "ts": int(now)},
                     workspace=Path(workspace))
    except OSError:
        pass  # the hold record is the decision; the mirror only shows it


def _same_family(limited_model: Optional[str], launch_model: Optional[str]) -> bool:
    """A limit on another model family does not stop a core that runs this one."""
    mine, theirs = qa._model_family(launch_model), qa._model_family(limited_model)
    return not (mine and theirs and mine != theirs)


def _same_account(held_account: Optional[str], launch_account: Optional[str]) -> bool:
    """A hold binds only the account it was seen under; an unknown side keeps it binding."""
    return not (held_account and launch_account and held_account != launch_account)


def _binds(hold: dict, launch_model: Optional[str], launch_account: Optional[str]) -> bool:
    # A hold set while the account was unreadable says nothing about an account read since.
    if hold.get("account_unread") and launch_account:
        return False
    return _same_family(hold.get("model"), launch_model) and _same_account(hold.get("account"), launch_account)


_RESOLVE_CCD = 'source "$1/src/claude_config_dir.sh" && resolve_claude_config_dir "$1" core-limit-hold'


# A stuck helper must not stall a reading: past this the seat is unknown.
_RESOLVE_TIMEOUT_S = 3.0
_seat_cache: dict = {}


def _launch_config_dir() -> Optional[str]:
    """The config dir the launcher runs the core in, from the launcher's own resolver
    (src/claude_config_dir.sh): the configured seat over a caller's CLAUDE_CONFIG_DIR, so the
    watchdog reads the seat it launches. None where the launcher would refuse to start, and
    where the resolver cannot be run or does not answer in time (unknown, never the caller's)."""
    from sutando_config import _find_repo_root
    repo = _find_repo_root()
    if repo is None:
        return None
    key = _seat_inputs(repo)
    if key is not None and key in _seat_cache:
        return _seat_cache[key]
    seat, answered = _resolve_seat(repo)
    if key is not None and answered:
        if len(_seat_cache) >= 32:
            _seat_cache.clear()
        _seat_cache[key] = seat
    return seat


def _seat_inputs(repo) -> Optional[tuple]:
    """Everything the resolver's answer depends on: the environment, and the files it reads as
    they stand now. None when they cannot be named, so the answer is not kept."""
    import sutando_config as sc
    root = Path(repo)
    files = [root / "sutando.config.json", root / "sutando.config.local.json",
             root / "scripts" / "sutando-config.sh", root / "src" / "claude_config_dir.sh"]
    try:
        repo_cfg = sc._expand_vars(sc._deep_merge(sc._load_json(files[0]), sc._load_json(files[1])), root)
        files.append(sc._workspace_layer_path(repo_cfg, root))
    except Exception:  # noqa: BLE001 - an unreadable config is resolved afresh each time
        return None

    def stamp(path: Path):
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    return (str(root), tuple(sorted(os.environ.items())), tuple((str(f), stamp(f)) for f in files))


def _resolve_seat(repo) -> tuple:
    """(seat, whether the resolver answered): one that could not run, timed out, failed or was killed did not."""
    import subprocess
    from session_config_hooks import kill_group
    try:
        proc = subprocess.Popen([bash_exe(), "-c", _RESOLVE_CCD, "core-limit-hold", str(repo)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        return None, False
    try:
        out, _err = proc.communicate(timeout=_RESOLVE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        with contextlib.suppress(Exception):
            proc.communicate(timeout=1)
        return None, False
    except (OSError, subprocess.SubprocessError):
        kill_group(proc)
        return None, False
    # Command substitution drops trailing newlines only; a seat name may end in spaces.
    seat = (out or "").rstrip("\n")
    # rc 2 is the resolver's "helper absent, the caller's CLAUDE_CONFIG_DIR used" success; any
    # other exit, or a signal, is no answer, so it is never kept.
    answered = proc.returncode in (0, 2)
    return (seat if answered and seat else None), answered


def launch_config_dir() -> Optional[str]:
    """The config dir the core launches in, for a pool that derives its seats' folders from it."""
    return _launch_config_dir()


def launch_identity(workspace: Path, config_dir: Optional[str] = None) -> tuple:
    """(model, account) the next launch would run as, read the way the gate reads them."""
    config_dir = _launch_config_dir() if config_dir is None else config_dir
    return launch_model(workspace, config_dir), account_fingerprint(config_dir)


def launch_model(workspace: Path, config_dir: Optional[str]) -> Optional[str]:
    """The model a launch in `config_dir` passes: in the core's folder the core's own pick (core_model_pick,
    its --model), else what the folder resolves; a worker's own folder is its own."""
    import core_model_pick
    pick = core_model_pick.get(workspace) if _is_core_folder(config_dir) else ""
    return pick or qa.seat_model(qa.SeatEnv(True, None, config_dir), Path(workspace))


def _core_folder() -> Optional[str]:
    try:
        from sutando_config import resolve_claude_sutando_config_dir
        return str(resolve_claude_sutando_config_dir())
    except Exception:  # noqa: BLE001 - unresolved: only the launcher's own export says
        return os.environ.get("CLAUDE_CONFIG_DIR") or None


def _is_core_folder(config_dir: Optional[str]) -> bool:
    core = _core_folder()
    return config_dir is None or (core is not None and os.path.realpath(config_dir) == os.path.realpath(core))


# The account the running core was launched with, recorded when the gate lets it launch: a limit its
# screen shows is that account's, even after the config names another one before a restart.
LAUNCH_ACCOUNT_FILE = "core-launch-account.json"
CORE_SESSION = "sutando-core"


def record_launch_account(workspace: Path, account: Optional[str], now: Optional[float] = None,
                          seat: Optional[str] = None, config_dir: Optional[str] = None,
                          run: Optional[str] = None, model: Optional[str] = None) -> None:
    """Keep the account the core (or worker `seat`) is being launched with. Never raises.
    Rewritten at every launch, so an account that cannot be read never leaves the last run's in
    place; a seat's record also names the folder it signs in from (`config_dir`) and, when given,
    the worker run (incarnation id) it was written for (`run`) and the model it started on (`model`).
    It also keeps the id of the folder's switch record as it stood (`switch_epoch`, None when none)
    and the id of that record's whole history (`history_epoch`, None when there was no record)."""
    if seat is not None and not seat:
        return
    record = {"account": account or None, "at": time.time() if now is None else now,
              "session": seat or os.environ.get("SUTANDO_TMUX_SESSION") or CORE_SESSION}
    if seat:
        record["config_dir"] = str(config_dir) if config_dir else None
        if run:
            record["run"] = str(run)
        if isinstance(model, str) and model.strip():
            record["model"] = model.strip()
    try:
        # Which record of its folder's sign-in this launch found: what shows, by identity, that it came after it.
        folder = (str(config_dir) if config_dir else None) if seat else _launch_config_dir()
        found = _switch_seen(Path(workspace), folder)
        record["switch_epoch"], record["switch_lineage"] = _epoch(found), _lineage(found)
        record["history_epoch"] = (_history_seen(Path(workspace)) or {}).get("id")
        write_status(_seat_file(LAUNCH_ACCOUNT_FILE, seat), record, workspace=Path(workspace))
    except (OSError, ValueError):
        pass


def _launch_record(workspace: Path, seat: Optional[str] = None) -> dict:
    """The launch record: {} when none was ever written (an install from before them), and
    {"unread": True} when one is there and cannot be read. The two are never the same answer."""
    try:
        data = json.loads(status_read_path(_seat_file(LAUNCH_ACCOUNT_FILE, seat),
                                           Path(workspace)).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {"unread": True}
    return data if isinstance(data, dict) and data else {"unread": True}


class Unread(ValueError):
    """A record a session's account is judged by is there and cannot be read: nothing is concluded."""


def _folder_account(folder) -> Optional[str]:
    """The account `folder` is signed in to; None when it holds no sign-in file at all. Raises Unread
    when that file is there and names no account (corrupt, unreadable, or signed out)."""
    account = account_fingerprint(str(folder))
    if account or not os.path.lexists(os.path.join(str(folder), ".claude.json")):
        return account
    raise Unread("folder sign-in")


def _record_account(record: dict) -> Optional[str]:
    account = record.get("account")
    return account if isinstance(account, str) and account else None


def running_account(workspace: Path, seat: Optional[str] = None) -> Optional[str]:
    """The account the running core (or worker `seat`) was launched with (record_launch_account),
    else None."""
    return _record_account(_launch_record(workspace, seat))


def seat_launch(workspace: Path, seat: str, run: str) -> tuple:
    """(account, folder) worker `seat`'s launch record names, from one read, only when it was written
    for worker run `run`; (None, None) for another run's, an unnamed run's or none."""
    record = _launch_record(workspace, seat)
    if not run or record.get("run") != run:
        return None, None
    return _record_account(record), _record_folder(record, seat)


def seat_launch_run(workspace: Path, seat: str, run: str) -> tuple:
    """(account, folder, model) worker `seat`'s launch record names, from one read, only when it was
    written for worker run `run`; (None, None, None) otherwise. `model` is None when unrecorded."""
    record = _launch_record(workspace, seat)
    if not run or record.get("run") != run:
        return None, None, None
    model = record.get("model")
    model = model if isinstance(model, str) and 0 < len(model) <= 64 else None
    return _record_account(record), _record_folder(record, seat), model


def seat_launch_at(workspace: Path, seat: str, run: str) -> Optional[float]:
    """When worker `seat`'s run `run` was launched, as its launch record says; None for another run's or none."""
    record = _launch_record(workspace, seat)
    at = record.get("at")
    if not run or record.get("run") != run or not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    return float(at)


def worker_model_in_use(workspace: Path, worker: str) -> tuple:
    """(model, source, ts) pool worker `worker` runs now: its last accepted switch (the model-switch
    record under state/workers/<id>/) when newer than its current run's launch, else the model that run
    was launched on; (None, None, None) when neither says."""
    import calendar
    import quota_status
    run = quota_status.worker_run(Path(workspace), worker) or {}
    seat, rid = str(run.get("seat") or ""), str(run.get("id") or "")
    if not seat or not rid:
        return None, None, None
    launched = seat_launch_at(workspace, seat, rid)
    try:
        rec = json.loads((Path(workspace) / "state" / "workers" / worker / "model-switch.json").read_text(encoding="utf-8"))
        at = float(calendar.timegm(time.strptime(str(rec.get("ts")), "%Y-%m-%dT%H:%M:%SZ")))
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        rec, at = {}, None
    if rec.get("accepted") and isinstance(rec.get("model"), str) and at is not None \
            and launched is not None and at >= launched:
        return rec["model"], "model-switch.json", rec.get("ts")
    model = seat_launch_run(workspace, seat, rid)[2]
    return model, ("launch" if model else None), None


def binding_hold(workspace: Path, now: Optional[float] = None,
                 identity: Optional[tuple] = None) -> Optional[dict]:
    """The hold in force that would stop the next launch, else None. Read-only.
    A hold the owner switched away from (another model family or account) does not bind.
    `identity` is a (model, account) the caller already read, as launch_identity returns it."""
    hold = active_hold(workspace, now)
    if hold is None:
        return None
    model, account = launch_identity(workspace) if identity is None else identity
    return hold if _binds(hold, model, account) else None


def _relevant(limit: Optional[Limit], launch_model: Optional[str], since: Optional[float] = None) -> bool:
    return limit is not None and _same_family(limit.model, launch_model) \
        and not (isinstance(since, (int, float)) and limit.at <= since)


def _incident_ref(hold: dict) -> str:
    """A short id for this pause, so two pauses with the same reset time read differently."""
    return str(int(float(hold.get("started_at") or 0) * 1000))[-6:].zfill(6)


def _task_predates(path: Path, started: object) -> bool:
    """Whether a task's server timestamp is before the hold opened, beyond the clock-skew margin.
    A missing or unreadable timestamp reads as predating, so the task waits for the core."""
    from datetime import datetime
    if not isinstance(started, (int, float)):
        return False
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("timestamp:"):
                stamp = datetime.fromisoformat(line.split(":", 1)[1].strip().replace("Z", "+00:00"))
                return stamp.timestamp() < started - CLOCK_SKEW_S
    except (OSError, ValueError):
        return True
    return True


def _when_line(hold: dict) -> str:
    if isinstance(hold.get("reset_at"), (int, float)):
        return f"It resets {_when(hold['reset_at'])}"
    line = f"It tries again {_when(hold['until'])}"
    if hold.get("kind") == "usage-limit":
        line += f", then every {BACKOFF_BASE_S // 60} minutes until the limit lifts"
    return line


def _seat_model_switch() -> str:
    from hitl.recovery import SEAT_MODEL_SWITCH
    return SEAT_MODEL_SWITCH


def _every_model(hold: dict) -> bool:
    """Whether the held limit covers every model, so another model would be refused as well."""
    return hold.get("kind") == "usage-limit" and hold.get("all_models") is True


def _notice_body(hold: dict, card: bool = False) -> str:
    from result_markers import neutralize_markers
    if hold.get("seat"):
        who = hold.get("seat_label") or hold["seat"]
        return "[dm-only]\n" + neutralize_markers(
            f"Your worker {who} is paused: {hold['reason'].split(': ', 1)[-1]} (pause {_incident_ref(hold)}).\n\n"
            f"{_when_line(hold)}, and it continues by itself after that.\n\n"
            f'To restart it now, reply to this message with "retry now". {_seat_model_switch()}\n')
    lead = (f"Your Sutando core is paused: {hold['reason'].split(': ', 1)[-1]} (pause {_incident_ref(hold)}).\n\n"
            f"{_when_line(hold)}, and the core starts again by itself after that. Messages you send meanwhile "
            "wait and are answered then.\n\n")
    if _every_model(hold):
        return "[dm-only]\n" + neutralize_markers(
            lead + 'To keep working now, switch to another Claude account: send "switch account" here, or sign '
            'in with another account under Agent Settings, Runtime. Send "retry now" to try again at once.\n')
    where = ('pick a model on the "Your agent\'s model" card I left you, or under Agent Settings, Runtime, Model'
             if card else "pick a model in the core-model card under Agent Settings, Runtime, Model")
    return "[dm-only]\n" + neutralize_markers(
        lead + 'To keep working now, reply to this or just send "switch to sonnet" (or another model: '
        f"haiku, opus, fable), or {where}. "
        'Send "retry now" to try the current model again at once.\n')


def _present_card(hold: dict, card_entry: str, now: float) -> bool:
    """Start the desktop's core-model card for this hold, fail-open. True when it was started.
    Detached: the card's DM mirror may take its own deadline, and the launch must not wait on it."""
    import subprocess
    body = f"Paused: {hold['reason'].split(': ', 1)[-1]}. Pick another model to keep working now."
    # The card lasts as long as the hold; a pause of 5-minute tries outlasts any one, so decide renews it.
    ttl = CARD_RENEW_S if _renewed_card(hold) else int(max(600, float(hold.get("until") or now) - now))
    try:
        subprocess.Popen([sys.executable, card_entry, "present", "core-model", "--set", f"body={body}",
                          "--ttl", str(ttl)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    hold["card_until"] = now + ttl
    return True


def _renewed_card(hold: dict) -> bool:
    """Whether the hold is a pause of 5-minute tries, whose card is renewed rather than timed to it."""
    return hold.get("kind") == "usage-limit" and hold.get("reset_at") is None


def _dismiss_card(card_entry: str) -> bool:
    """Take down the core-model card `_present_card` shows (the one with no room), detached and
    fail-open, through the presenter's own list and dismiss. True when it was started."""
    import subprocess
    script = ("import subprocess, sys\n"
              "out = subprocess.run([sys.executable, sys.argv[1], 'list'], capture_output=True, text=True).stdout\n"
              "for f in (line.split() for line in out.splitlines()):\n"
              "    if f[1:3] == ['core-model', '-']:\n"
              "        subprocess.run([sys.executable, sys.argv[1], 'dismiss', f[0]])\n")
    try:
        subprocess.Popen([sys.executable, "-c", script, card_entry], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def _retire_card(hold: dict, card_entry: Optional[str]) -> bool:
    """Take down a model card still up for a limit on every model, whose controls cannot get round it.
    True when the hold changed."""
    if not hold.get("card_presented") or not (card_entry and Path(card_entry).is_file()) \
            or not _dismiss_card(card_entry):
        return False
    hold["card_presented"] = False
    hold.pop("card_until", None)
    return True


def _renew_card(hold: dict, card_entry: Optional[str], now: float) -> bool:
    """Present the pause's card again when it would lapse before this hold ends, or first when none
    is up yet; on a limit on every model, take one still up down. True when the hold changed. Any caller
    with a presenter does it: the one that recorded the refusal may have had none."""
    if _every_model(hold):
        return _retire_card(hold, card_entry)
    if not _renewed_card(hold) or hold.get("notice_surface"):
        return False
    shown = hold.get("card_until")
    if isinstance(shown, (int, float)) and shown >= hold["until"]:
        return False
    if not (card_entry and Path(card_entry).is_file()) or not _present_card(hold, card_entry, now):
        return False
    hold["card_presented"] = True
    return True


def _ensure_notice(workspace: Path, hold: dict, card_entry: Optional[str] = None,
                   now: Optional[float] = None, card_surface: bool = False, account_card: bool = False) -> bool:
    """Queue the hold's owed DM under its stable name, once, and present the core-model card
    with it when the launcher provides one. True when it is queued.
    A retry rewrites the same name, so it cannot become a second message. With `card_surface`
    the monitor's recovery card is this incident's one surface, so no text notice is sent; with
    `account_card` the core's quota card, already posted, is it (core_quota_notice)."""
    if hold.get("notice_queued"):
        return False
    if account_card:
        hold["notice_queued"], hold["notice_surface"] = True, "account-card"
        return True
    if card_surface:
        hold["notice_queued"], hold["notice_surface"] = True, "card"
        return True
    from local_record import write_text_whole
    # The model card's controls cannot get round a limit on every model; the DM offers the account.
    card = bool(card_entry) and Path(card_entry).is_file() and not _every_model(hold)
    body = _notice_body(hold, card)
    try:
        write_text_whole(Path(workspace) / "results" / hold["notice"], body)
    except OSError:
        return False
    hold["notice_queued"] = True
    hold["notice_line"] = body.split("\n", 1)[1].split("\n", 1)[0]
    if card:
        hold["card_presented"] = _present_card(hold, card_entry, time.time() if now is None else now)
    return True


def _hold_until(limit: Limit, strikes: int, now: float) -> float:
    if limit.reset_at and now < limit.reset_at <= now + MAX_RESET_WAIT_S:
        # A usage limit lifts at its reset and no sooner: a launch before it is refused again.
        if limit.kind != "usage-limit" and limit.reset_at - now > LONG_RESET_S:
            return now + LONG_RESET_RECHECK_S
        return limit.reset_at + RESET_GRACE_S
    if limit.kind == "usage-limit":
        # No reset to read: a flat retry brings the core back within 5 minutes of the lift.
        return now + BACKOFF_BASE_S
    return now + min(BACKOFF_BASE_S * 2 ** (strikes - 1), BACKOFF_CAP_S)


def _readable(when, now) -> bool:
    """Whether `when` reads as a time: a number at most MAX_RESET_WAIT_S past `now`, or already past."""
    return isinstance(when, (int, float)) and not isinstance(when, bool) and when <= now + MAX_RESET_WAIT_S


def _waitable(when, now) -> bool:
    """Whether the gate can wait for a reset at `when`: a time ahead of `now`, at most MAX_RESET_WAIT_S out."""
    return _readable(when, now) and now < when


def _without_reset(limit: Limit, keep) -> Limit:
    """`limit`, with its reset dropped unless `keep` accepts it."""
    from dataclasses import replace
    return limit if limit.reset_at is None or keep(limit.reset_at) else replace(limit, reset_at=None)


def _known_reset(limit: Limit, now: float) -> Limit:
    """`limit` with its reset only when the gate can wait for it. Any other (past, negative, NaN,
    infinite, epoch milliseconds, not a number) is an unknown reset, so the hold's timing, its
    incident and its words all read it as none."""
    return _without_reset(limit, lambda when: _waitable(when, now))


def _same_help(hold: dict, limit: Limit) -> bool:
    """Whether the hold's DM still says what helps with `limit`: another model, or another account.
    A usage limit that names no scope says nothing new, so it is the pause's own."""
    if limit.kind == "usage-limit" and limit.all_models is None:
        return True
    return _every_model(hold) == (limit.kind == "usage-limit" and limit.all_models is True)


def _same_window(hold: dict, limit: Limit) -> bool:
    """Whether `limit` is the hold's usage window, as far as both name one: another window is another limit."""
    return not (hold.get("window") and limit.window and hold.get("window") != limit.window)


def _next_try(hold: Optional[dict], limit: Limit, recent: bool, launch_account: Optional[str]) -> bool:
    """Whether `limit` refused the run a timed release let out, with no reset on either: the next
    try of the same pause, not a new one. A model or account switch, a limit of another window or
    that needs other help (another account, not another model, or the reverse), or a run the
    provider served since the release, starts a new pause and DM."""
    return bool(hold and recent and hold.get("status") == "released" and hold.get("notice")
                and hold.get("released_by") == "timer" and not hold.get("resumed_at")
                and hold.get("kind") == limit.kind == "usage-limit"
                and _same_help(hold, limit) and _same_window(hold, limit)
                and hold.get("reset_at") is None and limit.reset_at is None
                and _same_family(hold.get("model"), limit.model)
                and _same_account(hold.get("account"), launch_account))


def _filled(limit: Limit, found: list, now: Optional[float] = None) -> Limit:
    """`limit` with the reset, window and scope it does not say taken from the other records of
    the same kind of refusal, newest first: the CLI's banner and the provider's record are one limit.
    A reset already past, another window's, or another model's own limit's is not this limit's, and
    a record that lifts at another time is another limit, so its scope is not this one's either."""
    from dataclasses import replace
    floor = limit.at if now is None else max(now, limit.at)
    for other in sorted(found, key=lambda lim: lim.at, reverse=True):
        if other is limit or other.kind != limit.kind:
            continue
        if other.all_models is not True and not _same_family(other.model, limit.model):
            continue
        if other.reset_at is not None and other.reset_at <= floor:
            continue  # that limit has lifted, so it lends neither reset nor scope
        if (limit.reset_at is not None and other.reset_at is not None
                and abs(limit.reset_at - other.reset_at) > SAME_RESET_S):
            continue
        same_window = not (limit.window and other.window and limit.window != other.window)
        # A model's own reset says nothing of when a limit on every model lifts.
        covers = limit.all_models is not True or other.all_models is True
        if limit.reset_at is None and other.reset_at is not None and same_window and covers:
            limit = replace(limit, reset_at=other.reset_at)
        if limit.window is None and limit.all_models is None:
            limit = replace(limit, window=other.window, all_models=other.all_models)
    return limit


@dataclass(frozen=True)
class Decision:
    launch: bool
    hold: Optional[dict]
    line: str


def decide(workspace: Path, now: Optional[float] = None, *, seat: Optional[str] = None, **kw) -> Decision:
    """Launch, or hold and say why. The one writer of the hold record.
    `evidence` adds limits the caller observed itself, such as a live core's limit screen. A worker
    `seat` has its own record, and only that evidence: the provider record and status are the core's."""
    with _hold_guard(workspace, seat):
        return _decide(workspace, now, seat=seat, **kw)


def _decide(workspace: Path, now: Optional[float] = None, *, quota=None,
            projects_dir: Optional[Path] = None, launch_model: Optional[str] = None,
            launch_account: Optional[str] = None, card_entry: Optional[str] = None,
            evidence: tuple = (), seat: Optional[str] = None, seat_label: Optional[str] = None,
            card_surface: bool = False, account_card: bool = False) -> Decision:
    now = time.time() if now is None else now
    workspace = Path(workspace)
    hold = read_hold(workspace, seat)
    if hold and hold.get("status") == "held":
        admitted = _admit_arrivals(workspace, hold)
        if admitted is not hold:
            hold = admitted
            _write_hold(workspace, hold, seat)
    if active_hold(workspace, now, seat) and _binds(hold, launch_model, launch_account):
        queued = _ensure_notice(workspace, hold, card_entry, now, card_surface, account_card)
        if _renew_card(hold, card_entry, now) or queued:
            _write_hold(workspace, hold, seat)
        return Decision(False, hold, status_line(hold))
    # Who ran last: the record's account, else the launcher a released legacy hold remembered.
    last = (hold or {}).get("account") or (hold or {}).get("launch_account")
    switched = bool(launch_account and last and last != launch_account)
    since = now if switched else (hold or {}).get("account_at")
    if quota is None and not seat:
        rec = qa.read_quota_record(workspace, now)
        quota = rec.payload if rec else None
    # Judged by the account this launch signs in as: the next one when known, else the folder's.
    mine = quota if launch_account else qa.trusted_record(quota)
    own = () if seat else (record_evidence(mine, now, launch_account),
                           transcript_evidence(projects_dir, now))
    # A reset that is no time at all (epoch ms, infinite, NaN) must not hide another record's real one.
    found = [_without_reset(lim, lambda when: _readable(when, now))
             for lim in (*own, *evidence) if _relevant(lim, launch_model, since)]
    # A reset the gate cannot wait for is no reset, before the hold's timing, incident and words read it.
    limit = _known_reset(_filled(max(found, key=lambda lim: lim.at), found, now), now) if found else None
    seen = hold.get("evidence_at") if hold else None
    if limit is not None and (not isinstance(seen, (int, float)) or limit.at > seen):
        last_end = hold.get("until") if hold else None
        recent = isinstance(last_end, (int, float)) and now - last_end < STRIKE_MEMORY_S
        released = hold.get("released_at") if hold and hold.get("status") != "held" else None
        if isinstance(released, (int, float)):
            # After a release, only a limit that ends the very next run counts as the same trouble.
            recent = limit.at - released < BACKOFF_BASE_S
        strikes = int(hold.get("strikes") or 0) + 1 if hold and recent else 1
        # An incident runs until the core is let out, needs other help or meets another window; a hold after a
        # release is a new one, except the next try of a usage limit with no reset to read: one DM per pause.
        next_try = _next_try(hold, limit, recent, launch_account)
        goes_on = bool(hold and hold.get("status") == "held" and _same_help(hold, limit) and _same_window(hold, limit))
        same_pause = bool(hold and hold.get("notice") and (goes_on or next_try))
        new = {
            "status": "held", "kind": limit.kind, "model": limit.model, "source": limit.source,
            "reset_at": limit.reset_at, "evidence_at": limit.at, "set_at": now,
            "until": _hold_until(limit, strikes, now), "strikes": strikes,
            "account": launch_account, "account_at": since,
        }
        if limit.kind == "usage-limit":
            # A refusal that names no window or scope is the pause's own, so what the pause named stays.
            pinned = hold if same_pause else {}
            new.update(window=limit.window or pinned.get("window"),
                       all_models=pinned.get("all_models") if limit.all_models is None else limit.all_models)
        if not launch_account:
            new["account_unread"] = True
        if seat:
            new.update(seat=seat, seat_label=seat_label or seat)
        new["reason"] = status_line(new)
        if same_pause:
            for key in ("started_at", "notice", "notice_queued", "notice_line", "present_at_hold", "held_tasks"):
                new[key] = hold.get(key)
            # The pause's card and the surface its DM went on go on with it, so a renewal knows both.
            new.update({key: hold[key] for key in ("card_presented", "card_until", "notice_surface") if key in hold})
            new["started_at"] = new["started_at"] or hold.get("set_at") or now
            if next_try:
                live = _live_tasks(workspace)
                new["held_tasks"] = [t for t in new.get("held_tasks") or [] if t in live]
            _renew_card(new, card_entry, now)
        else:
            from proactive_routing import proactive_filename
            live = _live_tasks(workspace)
            # Tasks a previous hold took in that the core has not answered still wait.
            carried = [t for t in (hold or {}).get("held_tasks") or [] if t in live]
            new["started_at"] = now
            new["notice"] = proactive_filename(f"core-limit-hold-{int(now * 1000)}")
            new["notice_queued"] = False
            new["held_tasks"] = carried
            new["present_at_hold"] = [t for t in live if t not in carried][-HELD_TASKS_MAX:]
            if _every_model(new) and hold and hold.get("card_presented"):
                # The last pause's model card is still up; the first caller with a presenter takes it down.
                new.update(card_presented=True, card_until=hold.get("card_until"))
                _renew_card(new, card_entry, now)
        _ensure_notice(workspace, new, card_entry, now, card_surface, account_card)
        _write_hold(workspace, new, seat)
        if not seat:
            _mirror_core_status(workspace, "paused", new["reason"], now)
        return Decision(False, new, new["reason"])
    was_held = bool(hold and hold.get("status") == "held")
    if was_held:
        # Past the gate above, a hold that still binds this launch is one whose time ran out.
        by = "timer" if _binds(hold, launch_model, launch_account) else "switch"
        hold = dict(hold, status="released", released_at=now, released_by=by,
                    released_numbers=_numbers(_account_record(mine, launch_account)))
        if launch_account and not hold.get("account"):
            # Not the old limit's owner, only who launched: the next switch is seen against it.
            hold["launch_account"] = launch_account
    if switched:
        hold = dict(hold, account=launch_account, account_at=now)
    # Record the launch account on any record that carries none: a switch is only seen against it.
    # Never onto a hold this launch released: that limit is not this account's to claim.
    first_sight = bool(launch_account and not was_held and not (hold or {}).get("account"))
    if first_sight:
        hold = dict(hold or {"status": "none"}, account=launch_account)
    resumed = (not was_held and _awaiting_resume(hold, now)
               and _served_after(mine, hold, launch_account))
    if resumed:
        hold = dict(hold, resumed_at=now)
    if was_held or switched or first_sight or resumed:
        _write_hold(workspace, hold, seat)
    if was_held and not seat:
        _mirror_core_status(workspace, "starting", "resuming after a provider limit", now)
    return Decision(True, hold, "")


def clear(workspace: Path, now: Optional[float] = None, by: Optional[str] = None,
          mirror: bool = True, seat: Optional[str] = None, expect: Optional[dict] = None,
          identity: Optional[tuple] = None) -> Optional[dict]:
    """Lift the hold. Its evidence stays recorded, so only a new refusal re-arms it.
    `mirror` False leaves core-status alone, for a core that is running and writes its own.
    With `expect` (the hold as the caller read it) only that pause is lifted while still held, and with
    `identity` (model, account) only while it is in force and binds that launch; else None, nothing written."""
    at = time.time() if now is None else now
    with _hold_guard(workspace, seat):
        hold = read_hold(workspace, seat)
        if expect is not None and not _still_paused(hold, expect, at, identity):
            return None
        if not hold or hold.get("status") != "held":
            return hold
        hold = dict(_admit_arrivals(workspace, hold), status="cleared", released_at=at)
        if by:
            hold["cleared_by"] = by
        _write_hold(workspace, hold, seat)
    if mirror and not seat:
        _mirror_core_status(workspace, "starting", "resuming after a provider limit", hold["released_at"])
    return hold


def _still_paused(hold: Optional[dict], expect: dict, at: float, identity: Optional[tuple]) -> bool:
    if not (hold and hold.get("status") == "held" and same_pause(hold, expect)):
        return False
    if identity is None:
        return True
    return isinstance(hold.get("until"), (int, float)) and at < hold["until"] and _binds(hold, *identity)


def reinstate(workspace: Path, now: Optional[float] = None, by: Optional[str] = None,
              mirror: bool = True, seat: Optional[str] = None) -> Optional[dict]:
    """Put back the hold `clear(by=by)` lifted for a restart that did not happen, in force long
    enough for the owner's next "retry now" to count. Any other record is left as it is."""
    at = time.time() if now is None else now
    with _hold_guard(workspace, seat):
        hold = read_hold(workspace, seat)
        if not hold or hold.get("status") != "cleared" or hold.get("cleared_by") != by:
            return hold
        back = {k: v for k, v in hold.items() if k not in ("released_at", "cleared_by")}
        until = hold.get("until") if isinstance(hold.get("until"), (int, float)) else 0.0
        back.update(status="held", until=max(float(until), at + BACKOFF_BASE_S), reinstated_at=at)
        _write_hold(workspace, back, seat)
    if mirror and not seat:
        _mirror_core_status(workspace, "paused", back.get("reason") or status_line(back), at)
    return back


def hold_while_wedged(workspace: Path, text: Optional[str], now: Optional[float] = None,
                      seat: Optional[str] = None, seat_label: Optional[str] = None,
                      card_surface: bool = False, account_card: bool = False) -> Optional[dict]:
    """The hold in force for a live core (or worker `seat`) stuck at a provider-limit screen,
    recorded from that screen's text when none is, so the owner gets the notice (or, with
    `card_surface`, the monitor's card alone; with `account_card`, the quota card already posted)
    and a bare reply counts. Else None."""
    now = time.time() if now is None else now
    workspace = Path(workspace)
    hold = read_hold(workspace, seat) or {}
    released = hold.get("released_at")
    if hold.get("status") != "held" and isinstance(released, (int, float)) and 0 <= now - released < REARM_GRACE_S:
        return None
    model, account = (None, None) if seat else launch_identity(workspace)
    # A limit is the account its session launched on (a seat's: unknown stays unknown), not one named since.
    # A core launched unread takes the folder's, unless the folder was seen switching after that launch.
    record = {} if seat else _launch_record(workspace)
    account = running_account(workspace, seat) if seat else (_record_account(record) or account)
    if not seat and "account" in record and not _record_account(record) and _switched_since(workspace, record, now):
        account = None
    # The caller has judged the screen a limit; text that names none is still this core's limit.
    limit = classify_text(text or "", now, model, PANE_SOURCE) or Limit("usage-limit", now, None, model, PANE_SOURCE)
    decide(workspace, now, evidence=(limit,), launch_model=limit.model or model, launch_account=account,
           seat=seat, seat_label=seat_label, card_surface=card_surface, account_card=account_card)
    return active_hold(workspace, now, seat)


def _switched_since(workspace: Path, record: dict, now: float) -> bool:
    """Whether the core's folder now reads another account than the first one read after the launch
    `record` was written. A token refresh keeps the account, a return to it is no switch, and a switch
    before that first reading cannot be placed after the launch: each keeps the hold."""
    at = record.get("at")
    switch = observe_session_switch(workspace, None, now) or {}
    return isinstance(at, (int, float)) and switch.get("base_launch_at") == at \
        and bool(switch.get("base_account")) and switch.get("account") != switch["base_account"]


def release_on_account_change(workspace: Path, now: Optional[float] = None, account: Optional[str] = None,
                              seat: Optional[str] = None, live: bool = False) -> Optional[dict]:
    """Lift a hold seen under one account once the core is on another: a limit is the account's.
    `account` is the account now in use. By default it is the one the next launch would use; with
    `live` (a core is running), the one that core was launched with, so a config naming another
    account does not release a core still running on the held one. A hold that recorded no account,
    or an account that cannot be read now, is left as it is."""
    hold = read_hold(workspace, seat)
    if not hold or hold.get("status") != "held":
        return None
    held = hold.get("account")
    if account is None:
        account = (running_account(workspace) if live and not seat else None) or launch_identity(workspace)[1]
    now_on = account
    if not held or not now_on or held == now_on:
        return None
    return clear(workspace, now, by="account-change", seat=seat, expect=hold)


# A sign-in file Claude Code keeps in plain text: while it is there, a running session does not pick
# up another session's new sign-in by itself.
STORED_SIGNIN = ".credentials.json"
ACCOUNT_CONTINUE_FILE = "core-account-continue.json"
CONTINUE_UNCONFIRMED = ("I couldn't confirm that the core received \"continue\" after the account switch. If it "
                        "still shows its usage limit, send it a message to resume it.")


def stored_signin(folder) -> bool:
    """Whether `folder` holds a stored sign-in file. Existence only: the file is never opened."""
    return bool(folder) and os.path.lexists(os.path.join(str(folder), STORED_SIGNIN))


# Each change of a folder's sign-in is one switch, numbered per folder; a session stopped at its limit
# is sent one continue per switch, judged by the switch and never by the account it launched on.
SWITCH_FILE = "core-signin-switches.json"
# A limit banner alone counts as stopped by a switch this long after it; the CLI's stopped line always.
SWITCH_FRESH_S = 30 * 60.0


def _state_lock(workspace: Path, name: str):
    """Exclusive lock for a read-then-write of state record `name` across processes. The worker pool's
    account move takes the same lock for a seat's SEAT_CONTINUE_FILE (`_seat_lock`)."""
    return locked_file(Path(workspace) / "state" / f".{name}.lock", create_mode=0o666)


# In the switch record: when a record that was there and could not be read was written anew. A folder
# with no entry after that is not a first sight; its next reading counts as a change.
HISTORY_LOST = "history_lost_at"
# In the switch record: a random id for the record's whole history. It stays through every ordinary
# change, and a record written anew (lost history, or a file that had vanished) starts another.
HISTORY_EPOCH = "history_epoch"


def _folder_key(folder) -> str:
    import hashlib
    return hashlib.sha256(os.path.realpath(str(folder)).encode()).hexdigest()[:16]


def observe_switch(workspace: Path, folder, launched: Optional[str] = None,
                   now: Optional[float] = None, core_launch_at: Optional[float] = None) -> Optional[dict]:
    """The latest switch of `folder`'s sign-in, as {"key", "gen", "since", "account"}, recorded when
    the account read now differs from the last one seen. A folder seen for the first time counts as
    switched when `launched` (the session's launch account) differs from it. None when unread.
    Given `core_launch_at` (the core's own launch record time; never a seat's), the first account
    read after that launch is kept once as the core's baseline (CORE_BASELINE_FILE), returned as
    `base_account`/`base_launch_at`: the account the core is known to have had at or after it started."""
    if not folder:
        return None
    now = time.time() if now is None else now
    fk = _folder_key(folder)
    try:
        with _state_lock(workspace, SWITCH_FILE):
            # Read under the lock: an account read before it could record a switch back that never was.
            account = account_fingerprint(str(folder))
            if not account:
                return None
            try:
                data = json.loads(status_read_path(SWITCH_FILE, Path(workspace)).read_text(encoding="utf-8"))
            except FileNotFoundError:
                data = {}  # none was ever written: a first sight
            except ValueError:
                data = None
            if not isinstance(data, dict):
                # There, and not a record: every folder's history is lost, which is not the same as none.
                data = {HISTORY_LOST: now}
            fresh = not (isinstance(data.get(HISTORY_EPOCH), str) and data[HISTORY_EPOCH])
            if fresh:
                data[HISTORY_EPOCH] = uuid.uuid4().hex
            seen = data.get(fk)
            if fk not in data and HISTORY_LOST in data:
                seen = {"account": account, "gen": 1, "since": now, "from": None, "lost": True,
                        "lineage": uuid.uuid4().hex}
            elif fk not in data:
                seen = {"account": account, "gen": 1 if launched and launched != account else 0, "since": now,
                        "lineage": uuid.uuid4().hex}
            elif not _whole_switch(seen):
                # What it said cannot be read, so whether the sign-in changed is not known: it counts as changed now.
                kept = seen if isinstance(seen, dict) else {}
                gen, was = kept.get("gen"), kept.get("account")
                seen = {"account": account, "since": now, "from": was if isinstance(was, str) else None, "lost": True,
                        "gen": (gen if isinstance(gen, int) and not isinstance(gen, bool) and gen >= 0 else 0) + 1,
                        "lineage": uuid.uuid4().hex}  # what it said is lost for this folder: another lineage
            elif seen.get("account") != account:
                seen = {"account": account, "gen": int(seen.get("gen") or 0) + 1, "since": now,
                        "from": seen.get("account"), "lineage": _lineage(seen) or uuid.uuid4().hex}
            if not _lineage(seen):
                seen = {**seen, "lineage": uuid.uuid4().hex}
            if data.get(fk) != seen or not _epoch(seen) or fresh:
                # Every record written for a change, or anew, gets an id no clock gives: nothing kept for another matches.
                seen = {**seen, "epoch": uuid.uuid4().hex} if data.get(fk) != seen or not _epoch(seen) else seen
                data[fk] = seen
                write_status(SWITCH_FILE, data, workspace=Path(workspace))
            base = _core_baseline(workspace, core_launch_at, account) if core_launch_at is not None else {}
    except (OSError, ValueError, TypeError):
        return None
    return {**seen, **base, "key": f"{fk}:{seen['gen']}"}


def last_signin_change(workspace: Path, folder) -> Optional[dict]:
    """The last change of `folder`'s sign-in the monitors observed ({"account", "gen", "since"}), read only;
    None when none is kept."""
    seen = _switch_seen(workspace, folder)
    return None if seen is None or seen.get("unread") else seen


def _switch_seen(workspace: Path, folder) -> Optional[dict]:
    """last_signin_change for the checks that must not take an unreadable record for none: None when
    none is kept for `folder`, {"unread": True} when the record is there and cannot be read, or its
    entry for `folder` is not whole (an account, a generation and a time, each of its own kind)."""
    if not folder:
        return None
    try:
        data = json.loads(status_read_path(SWITCH_FILE, Path(workspace)).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"unread": True}
    if not isinstance(data, dict):
        return {"unread": True}
    fk = _folder_key(folder)
    if fk not in data:
        # After the record's history was lost, a folder with no entry yet is unknown, not unchanged.
        return {"unread": True} if HISTORY_LOST in data else None
    return data[fk] if _whole_switch(data[fk]) else {"unread": True}


def _history_seen(workspace: Path) -> Optional[dict]:
    """The switch record's history: None when no record was ever written (or it is gone),
    {"unread": True} when it is there and cannot be read, else {"id": its history id or None for a
    record from before they had one, "lost": whether this history began with a record written anew}."""
    try:
        data = json.loads(status_read_path(SWITCH_FILE, Path(workspace)).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"unread": True}
    if not isinstance(data, dict):
        return {"unread": True}
    value = data.get(HISTORY_EPOCH)
    return {"id": value if isinstance(value, str) and value else None, "lost": HISTORY_LOST in data}


def _lineage(seen) -> Optional[str]:
    """The id of a folder's unbroken run of entries in the switch record: it stays through every
    ordinary change of that folder's sign-in, and an entry written anew for the folder (it was not
    whole, or the record's history was lost) starts another. None for an entry from before they had one."""
    value = seen.get("lineage") if isinstance(seen, dict) else None
    return value if isinstance(value, str) and value else None


def _epoch(seen) -> Optional[str]:
    """The id a switch record's entry was written with (a random one, new for every change and every
    record written anew); None for an entry from before entries carried one."""
    value = seen.get("epoch") if isinstance(seen, dict) else None
    return value if isinstance(value, str) and value else None


def _whole_switch(seen) -> bool:
    """Whether a folder's entry in the switch record says what it must: an account, a generation and a
    time, each of its own kind. One that does not is no evidence that nothing changed."""
    gen, since = (seen.get("gen"), seen.get("since")) if isinstance(seen, dict) else (None, None)
    return (isinstance(seen, dict) and isinstance(seen.get("account"), str) and bool(seen["account"])
            and isinstance(gen, int) and not isinstance(gen, bool) and gen >= 0
            and isinstance(since, (int, float)) and not isinstance(since, bool) and math.isfinite(since))


# The first account the core's folder read after the core's launch, set once per core launch.
CORE_BASELINE_FILE = "core-launch-baseline.json"


def _core_baseline(workspace: Path, launch_at, account: str) -> dict:
    """The core's baseline for its launch at `launch_at`, set to `account` when none is kept for that
    launch. Called under the switch record's lock. Seats never set or move it."""
    try:
        kept = json.loads(status_read_path(CORE_BASELINE_FILE, Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        kept = {}
    if not isinstance(kept, dict) or kept.get("launch_at") != launch_at or not kept.get("account"):
        kept = {"launch_at": launch_at, "account": account}
        write_status(CORE_BASELINE_FILE, kept, workspace=Path(workspace))
    return {"base_launch_at": kept["launch_at"], "base_account": kept["account"]}


def switch_due(switch: Optional[dict], now: Optional[float] = None, stopped_line: bool = False) -> bool:
    """Whether a session stopped at its limit now is owed a continue for `switch`: a switch was seen,
    and the CLI says it stopped for it (`stopped_line`) or it is recent."""
    if not switch or int(switch.get("gen") or 0) < 1:
        return False
    now = time.time() if now is None else now
    return stopped_line or now - float(switch.get("since") or 0) <= SWITCH_FRESH_S


def observe_session_switch(workspace: Path, seat: Optional[str] = None,
                           now: Optional[float] = None) -> Optional[dict]:
    """observe_switch for the folder the core (or worker `seat`) signs in from. Never raises."""
    try:
        record = _launch_record(workspace, seat)
        at = record.get("at") if not seat and isinstance(record.get("at"), (int, float)) else None
        return observe_switch(workspace, launch_folder(workspace, seat), _record_account(record), now, at)
    except Exception:  # noqa: BLE001 - a reading only; the monitor goes on
        return None


# A continue nobody saw taken is looked at again this long after it was typed.
CONTINUE_AGAIN_S = 20.0


def continue_again(rec, now: Optional[float] = None, stopped_line: bool = False) -> bool:
    """Whether a session that stands stopped at an empty input box may be sent the continue of record `rec` once more:
    nobody saw it taken, or (`stopped_line`) the CLI still shows below its last turn that it stopped for the change, so
    that none ran since. Once per switch: a second one is never followed by a third."""
    now = time.time() if now is None else now
    return bool(isinstance(rec, dict) and not rec.get("again") and (rec.get("state") == "unknown" or (stopped_line and rec.get("state")))
                and now - float(rec.get("unknown_at") or rec.get("at") or 0) >= CONTINUE_AGAIN_S)


def claim_account_continue(workspace: Path, now: Optional[float] = None,
                           stopped_line: bool = False) -> Optional[str]:
    """The switch key to send the core's one "continue" for, claimed, else None: its folder's sign-in
    switched (switch_due), the folder holds no stored sign-in file, and no continue was claimed for
    that switch yet, or one that is due again (continue_again). A claim that cannot be recorded is None."""
    switch = observe_session_switch(workspace, None, now)
    if not switch_due(switch, now, stopped_line) or stored_signin(_launch_config_dir()):
        return None
    key = switch["key"]
    try:
        with _state_lock(workspace, ACCOUNT_CONTINUE_FILE):
            try:
                done = json.loads(status_read_path(ACCOUNT_CONTINUE_FILE, Path(workspace)).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                done = {}
            same = isinstance(done, dict) and done.get("key") == key
            if same and not continue_again(done, now, stopped_line) or isinstance(done, dict) and _newer_switch(done.get("key"), key):
                return None
            # The switch lock is held through the claim write, so no switch is recorded between them.
            with _state_lock(workspace, SWITCH_FILE):
                if not _current_switch(workspace, key):
                    return None
                # An earlier word nobody saw taken may still stand in the box: a send refused for it gives its record back.
                left = {"before": done} if same or isinstance(done, dict) and done.get("state") in LEFT_STATES else {}
                left.update({"again": True} if same else {})
                write_status(ACCOUNT_CONTINUE_FILE, {"key": key, "at": time.time() if now is None else now,
                                                     "state": "claimed", **left}, workspace=Path(workspace))
    except (OSError, ValueError):
        return None
    return key


# A worker seat's own record of its one continue; its writer is the pool's account move.
SEAT_CONTINUE_FILE = "account-move-continue.json"
# How a continue typed and never seen taken is recorded; a later switch of the account changes the word, not the box.
LEFT_STATES = ("unknown", "superseded")


def left_continue(workspace: Path, seat: Optional[str] = None, removed: bool = False,
                  now: Optional[float] = None, older_than: float = 0.0) -> bool:
    """Whether the account-switch continue typed for the core (or worker `seat`) may still stand in its input box:
    typed, never seen taken, and not removed or seen gone since, however long ago. `removed` records that it was taken out."""
    now = time.time() if now is None else now
    try:
        name = _seat_file(SEAT_CONTINUE_FILE, seat) if seat else ACCOUNT_CONTINUE_FILE
        with _state_lock(workspace, name):
            rec = json.loads(status_read_path(name, Path(workspace)).read_text(encoding="utf-8"))
            if not isinstance(rec, dict) or rec.get("state") not in LEFT_STATES or rec.get("removed") \
                    or now - float(rec.get("at") or 0) < older_than:
                return False
            if removed:
                write_status(name, {**rec, "removed": True}, workspace=Path(workspace))
            return True
    except (OSError, ValueError, TypeError):
        return False


def _current_switch(workspace: Path, key: str) -> bool:
    """Whether `key` ("<folder>:<gen>") is still its folder's latest recorded switch (the caller holds
    the switch record's lock): an observation older than a switch recorded since claims nothing."""
    try:
        fk, gen = key.rsplit(":", 1)
        data = json.loads(status_read_path(SWITCH_FILE, Path(workspace)).read_text(encoding="utf-8"))
        return int((data.get(fk) or {}).get("gen")) == int(gen)
    except (OSError, ValueError, TypeError, AttributeError):
        return False


# A limit seen this soon after an account change, or after the continue sent for it, may still be the old account's.
ACCOUNT_SETTLE_S = 120.0
# Sign-ins that differ from the recorded one keep the owner unasked for this long together, however often they change
# and also when none is ever recorded; one seen SWITCH_FRESH_S after the last starts anew.
UNRECORDED_QUIET_S = 600.0
UNRECORDED_FILE = "core-signin-unrecorded.json"
_UNRECORDED: dict = {}      # the same, for when it cannot be kept
_monotonic = time.monotonic
_AGES: dict = {}            # {(workspace, seat, what): (its time, its age when this process first saw it, _monotonic then)}


def _age(workspace: Path, seat: Optional[str], what: str, at: float, now: float) -> float:
    """Seconds since `at`, by this process's own running time from its first look on: a wall clock that is set neither
    prolongs nor ends a wait. A time still to come counts as now."""
    here = (str(workspace), seat or "", what)
    if _AGES.get(here, (None,))[0] != at:
        _AGES[here] = (at, max(0.0, now - at), _monotonic())
    _, then, seen = _AGES[here]
    return then + max(0.0, _monotonic() - seen)


def _unrecorded(workspace: Path, folder, switch: dict, account: Optional[str], now: float) -> dict:
    """{"account", "since": when this sign-in of `folder` was first seen without a record, "first": when the first of a run
    of them was, "over": the record it differed from}. For `account` seen now while `switch` is what is recorded, or with
    None only as it was kept. It outlives a monitor's restart; where it cannot be written it is kept in this process."""
    fk, over = _folder_key(folder), f"{switch.get('gen')}:{switch.get('epoch')}"

    def whole(kept) -> dict:
        return kept if isinstance(kept, dict) and all(isinstance(kept.get(k), str) for k in ("account", "over")) and all(
            _number(kept.get(k)) is not None for k in ("since", "first")) else {}

    def read() -> dict:
        try:
            data = json.loads(status_read_path(UNRECORDED_FILE, Path(workspace)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def keep(value: dict) -> None:
        _UNRECORDED[here] = value
        try:
            with _state_lock(workspace, UNRECORDED_FILE):
                write_status(UNRECORDED_FILE, {**read(), fk: value}, workspace=Path(workspace))
        except (OSError, ValueError):
            pass
    here = (str(workspace), fk)
    found = [k for k in (whole(read().get(fk)), whole(_UNRECORDED.get(here))) if k]
    kept = max(found, key=lambda k: k["since"], default={})
    recent = bool(kept) and now - kept["since"] <= SWITCH_FRESH_S
    if account is None:
        if kept and not recent and kept["account"] != switch.get("account"):
            keep({})            # the recorded sign-in is back for long: another one later is news
            return {}
        return kept
    if kept.get("account") != account or kept["over"] != over:
        kept = {"account": account, "since": now, "first": kept["first"] if recent else now, "over": over}
        keep(kept)
    return kept


def account_change(workspace: Path, seat: Optional[str] = None, now: Optional[float] = None) -> dict:
    """What the last change of the sign-in the core (or worker `seat`) runs on means for a usage limit it shows:
    {} with none on record, else {"since", "continued": it was sent continue for it, "waits": the limit may be the
    old account's, so no model is switched for it, "quiet": so soon after it that nobody is asked or told}. It is taken
    for the new account's ACCOUNT_SETTLE_S after the change or its continue, and only when that continue went out or the
    session made requests since; without either, SWITCH_FRESH_S after the change. A change nobody
    recorded counts from when it was first seen (_unrecorded), also once its record comes. Never raises."""
    now = time.time() if now is None else now
    try:
        folder = launch_folder(workspace, seat)
        switch = last_signin_change(workspace, folder) if folder else None
        account = account_fingerprint(str(folder)) if switch else None
        if account and account != switch.get("account"):
            seen = _unrecorded(workspace, folder, switch, account, now)
            age, together = (_age(workspace, seat, k, seen[k], now) for k in ("since", "first"))
            settling = age < ACCOUNT_SETTLE_S and together < UNRECORDED_QUIET_S
            return {"since": seen["since"], "continued": False, "waits": together <= SWITCH_FRESH_S,
                    "quiet": settling and not stored_signin(folder)}
        if not switch or int(switch.get("gen") or 0) < 1:
            return {}
        try:
            name = _seat_file(SEAT_CONTINUE_FILE, seat) if seat else ACCOUNT_CONTINUE_FILE
            rec = json.loads(status_read_path(name, Path(workspace)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec = {}
        rec = rec if isinstance(rec, dict) and rec.get("key") == f"{_folder_key(folder)}:{switch['gen']}" and not rec.get("removed") else {}
        state = rec.get("state") or ("sent" if rec else "")
        since, continued = float(switch.get("since") or 0), state in ("claimed", "sent")
        seen = _unrecorded(workspace, folder, switch, None, now)
        if seen.get("account") == switch.get("account") and seen["over"].split(":")[0] == str(int(switch["gen"]) - 1):
            since = seen["since"]       # this very change, first seen before its record came
        try:
            used = state == "sent" or _signin_use(workspace, seat)[2] in (None, LIKELY)
        except Unread:
            used = False
        age = _age(workspace, seat, "since", since, now)
        sent = _number(rec.get("at"))
        settling = age < ACCOUNT_SETTLE_S or (sent is not None and _age(workspace, seat, "sent", sent, now) < ACCOUNT_SETTLE_S)
        fresh = age <= SWITCH_FRESH_S
        return {"since": since, "continued": continued, "waits": fresh and (settling or not used),
                "quiet": fresh and settling and not stored_signin(folder)}      # with that file its restart is on its way
    except Exception:  # noqa: BLE001 - a reading only; the monitor goes on
        return {}


def _newer_switch(held, key: str) -> bool:
    """Whether claim key `held` names a later switch of the same folder than `key` ("<folder>:<gen>"):
    an observation made before another monitor's newer claim never replaces it."""
    try:
        hf, hg = str(held).rsplit(":", 1)
        kf, kg = key.rsplit(":", 1)
        return hf == kf and int(hg) > int(kg)
    except (TypeError, ValueError):
        return False


def settle_account_continue(workspace: Path, key: str, verdict: str, now: Optional[float] = None) -> None:
    """Record how the core's claimed continue for `key` ended (pane_gate.send_verdict): "sent" and
    "unknown" keep the claim (an unknown one is typed once more at most; "removed" is one taken out again), "refused" gives it back so the
    next pass may try. An unknown one is told by confirm_account_continue, if at all. Never raises."""
    try:
        with _state_lock(workspace, ACCOUNT_CONTINUE_FILE):
            done = json.loads(status_read_path(ACCOUNT_CONTINUE_FILE, Path(workspace)).read_text(encoding="utf-8"))
            if isinstance(done, dict) and done.get("key") == key:
                if verdict == "unknown" and done.get("state") == "unknown":
                    return
                before = done.pop("before", None) or {}
                if verdict == "removed":
                    verdict, done["removed"] = "unknown", True
                kept = {**done, "state": verdict}
                if verdict == "unknown":
                    kept["unknown_at"] = time.time() if now is None else now
                write_status(ACCOUNT_CONTINUE_FILE, before if verdict == "refused" else kept, workspace=Path(workspace))
    except (OSError, ValueError):
        pass


# How long a core whose continue was not confirmed may take to show a turn before the owner is told.
CONTINUE_CONFIRM_S = 120.0


def confirm_account_continue(workspace: Path, resumed: bool, now: Optional[float] = None) -> Optional[str]:
    """Close an unconfirmed continue by what the core's pane shows: "resumed" once a turn runs (nothing
    is said), "told" when none has after CONTINUE_CONFIRM_S (the owner is told once per switch), and
    "superseded" once its folder's sign-in switched again (nothing is said: only the latest switch reports)."""
    now = time.time() if now is None else now
    try:
        with _state_lock(workspace, ACCOUNT_CONTINUE_FILE):
            done = json.loads(status_read_path(ACCOUNT_CONTINUE_FILE, Path(workspace)).read_text(encoding="utf-8"))
            if not isinstance(done, dict) or done.get("state") != "unknown" or done.get("told"):
                return None
            # Held to the end, as the claim does: no switch is recorded between this check and the notice.
            with _state_lock(workspace, SWITCH_FILE):
                if not _current_switch(workspace, str(done.get("key") or "")):
                    # A switch recorded since is the one that counts: this one's continue says nothing.
                    write_status(ACCOUNT_CONTINUE_FILE, {**done, "state": "superseded"}, workspace=Path(workspace))
                    return "superseded"
                if resumed:
                    write_status(ACCOUNT_CONTINUE_FILE, {**done, "state": "sent"}, workspace=Path(workspace))
                    return "resumed"
                if now - float(done.get("unknown_at") or done.get("at") or now) < CONTINUE_CONFIRM_S:
                    return None
                write_status(ACCOUNT_CONTINUE_FILE, {**done, "told": True}, workspace=Path(workspace))
                _tell_owner(workspace, CONTINUE_UNCONFIRMED, "core-account-continue")
                return "told"
    except (OSError, ValueError, TypeError):
        return None


def account_continue_open(workspace: Path, now: Optional[float] = None) -> bool:
    """Whether the continue claimed for the latest switch of the core's folder is still open: claimed
    within CONTINUE_CONFIRM_S and not settled, or sent with its arrival unknown and the owner not told."""
    now = time.time() if now is None else now
    try:
        done = json.loads(status_read_path(ACCOUNT_CONTINUE_FILE, Path(workspace)).read_text(encoding="utf-8"))
        if not isinstance(done, dict) or done.get("state") not in ("claimed", "unknown") or done.get("told"):
            return False
        with _state_lock(workspace, SWITCH_FILE):
            if not _current_switch(workspace, str(done.get("key") or "")):
                return False
        return done["state"] == "unknown" or now - float(done.get("at") or 0) < CONTINUE_CONFIRM_S
    except (OSError, ValueError, TypeError):
        return False


# A seat held on one account while its folder is signed in to another is restarted, at most this
# many times per new account, each try this much later than the last (doubling).
SEAT_RESTART_FILE = "core-seat-account-restart.json"
SEAT_RESTART_MAX = 3
SEAT_RESTART_RETRY_S = 300.0
# Tries the pool skipped are given back, but only this many: a seat always skipped is let be.
SEAT_RESTART_MAX_SKIPS = 12


def seat_account_change(workspace: Path, seat: str, now: Optional[float] = None) -> Optional[str]:
    """The account a held worker `seat` would restart on, else None. Its hold's account must be the
    one its running process was launched with, and the one its folder is signed in to now must be
    read and differ. Anything unread is None: nothing restarts. Read-only; digests only."""
    hold = active_hold(workspace, now, seat) if seat else None
    held = (hold or {}).get("account")
    if not held or held != running_account(workspace, seat):
        return None
    return launch_account_change(workspace, seat)


def seat_switch_due(workspace: Path, seat: str, now: Optional[float] = None) -> Optional[str]:
    """The switch key a held worker `seat` is owed a continue for (switch_due), when its folder holds
    no stored sign-in file, else None. Read-only but for the switch record."""
    if not active_hold(workspace, now, seat) or stored_signin(launch_folder(workspace, seat)):
        return None
    switch = observe_session_switch(workspace, seat, now)
    return switch["key"] if switch_due(switch, now) else None


def launch_folder(workspace: Path, seat: Optional[str] = None) -> Optional[str]:
    """The Claude folder a worker `seat` was launched from (its launch record); the core's is the
    folder it launches in. None when not recorded."""
    return _record_folder(_launch_record(workspace, seat) if seat else {}, seat)


def signed_in(workspace: Path, seat: Optional[str] = None) -> str:
    """The fingerprint of the account the core's (or worker `seat`'s) folder is signed in to now, "none" when unread."""
    try:
        return account_fingerprint(str(launch_folder(workspace, seat) or "")) or "none"
    except Exception:  # noqa: BLE001 - a reading only
        return "none"


def on_launch_account(workspace: Path, session: str) -> str:
    """A token for still_signed_in while the folder of tmux session `session` is signed in to the very account that session
    was launched with. "" too when either cannot be read or was never recorded: for a caller that must not guess."""
    try:
        if not session:
            return ""
        seat = session
        record = _launch_record(workspace, seat) if _WORKER_SESSION.fullmatch(seat) else {}
        if not record:
            # A worker's watcher can start before its launch record is published.
            if os.environ.get("SUTANDO_INSTANCE_ID") or os.environ.get("SUTANDO_WORKER_ID"):
                return ""
            seat = None
            record = _launch_record(workspace)
        if record.get("session", seat or CORE_SESSION) != session:
            return ""
        launched, folder = _record_account(record), _record_folder(record, seat)
        folder = os.path.abspath(folder) if folder else None
        if not (launched and folder) or account_fingerprint(folder) != launched:
            return ""
        return base64.urlsafe_b64encode(json.dumps([folder, launched]).encode()).decode()
    except Exception:  # noqa: BLE001 - not known is a no
        return ""


def still_signed_in(token: str) -> bool:
    """on_launch_account's answer checked once more, from the token alone: the tmux server has another environment."""
    folder, launched = json.loads(base64.urlsafe_b64decode(token))
    return bool(launched) and account_fingerprint(folder) == launched


def _record_folder(record: dict, seat: Optional[str]) -> Optional[str]:
    if not seat:
        return _launch_config_dir()
    folder = record.get("config_dir")
    return folder if isinstance(folder, str) and folder else None


def _account_change(workspace: Path, seat: Optional[str]) -> Optional[tuple]:
    # One read of the launch record: a launch replacing it mid-check cannot pair two runs' accounts.
    record = _launch_record(workspace, seat)
    launched, folder = _record_account(record), _record_folder(record, seat)
    if not launched or not folder:
        return None
    now_on = account_fingerprint(folder)
    return (launched, now_on) if now_on and now_on != launched else None


def launch_account_change(workspace: Path, seat: Optional[str] = None) -> Optional[str]:
    """The account the folder of the core (or worker `seat`) is signed in to now, when it differs
    from the one that session was launched with; else None. Anything unread is None. Digests only."""
    change = _account_change(workspace, seat)
    return change[1] if change else None


def session_seat(env=None) -> tuple:
    """(is the core or a pool worker, its seat) for the Claude session whose environment is `env`:
    the core by its launcher's mark (seat None), a worker by its tmux session. (False, None) else."""
    env = os.environ if env is None else env
    if env.get("SUTANDO_WORKER_ID"):
        seat = env.get("SUTANDO_TMUX_SESSION") or ""
        return (True, seat) if _WORKER_SESSION.fullmatch(seat) else (False, None)
    if env.get("SUTANDO_CORE_SESSION") == "1" and not env.get("SUTANDO_INSTANCE_ID"):
        return True, None
    return False, None


# After its folder signs in to another account a session is HELD on its launch account (a stored
# sign-in file); else it is on the folder's account, PENDING then LIKELY until that is confirmed.
HELD, PENDING, LIKELY = "held", "pending", "likely"
SIGNIN_USE_FILE = "session-signin-use.json"
# How long a folder's sign-in must read the same before a session sharing it may be confirmed on it.
MOVE_SETTLE_S = 15 * 60.0
# Two readings of one window may give its reset this far apart; another account's is hours away.
RESET_SLACK_S = 60.0
_USE_KEYS = ("launched_at", "gen", "to", "epoch", "requests_ms", "grown", "confirmed", "filed", "before", "adopted", "transcript")
_LAUNCH_IDS = ("history_epoch", "switch_lineage", "switch_epoch")
_RECORD_WINDOWS = (("five_hour", "5h"), ("seven_day", "7d"))


def requests_from_statusline(status) -> Optional[float]:
    """Claude Code's running total of time spent in API requests (ms), which only a finished request
    raises; None when the status line input carries none."""
    cost = status.get("cost") if isinstance(status, dict) else None
    spent = cost.get("total_api_duration_ms") if isinstance(cost, dict) else None
    return float(spent) if isinstance(spent, (int, float)) and not isinstance(spent, bool) else None


def resets_from_statusline(status) -> dict:
    """{window: resets_at} for each usage window the status line input reports: numbers that belong
    to one account, so a different one is another account's reading. {} when it carries none."""
    limits = status.get("rate_limits") if isinstance(status, dict) else None
    out = {}
    for name, win in (limits.items() if isinstance(limits, dict) else ()):
        reset = win.get("resets_at") if isinstance(win, dict) else None
        if isinstance(reset, (int, float)) and not isinstance(reset, bool):
            out[str(name)] = float(reset)
    return out


def _seen_use(workspace: Path, seat: Optional[str], record: dict) -> dict:
    """What observe_session_use kept for this launch, {} when nothing. Only the keys in use are read:
    a file an earlier version wrote carries others, which say nothing here."""
    try:
        seen = json.loads(status_read_path(_seat_file(SIGNIN_USE_FILE, seat),
                                           Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    same = isinstance(seen, dict) and seen.get("launched_at") == record.get("at")
    return {k: seen[k] for k in _USE_KEYS if k in seen} if same else {}


def _number(value) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _of_this_change(seen: dict, switch: dict, now_on: str) -> bool:
    """Whether what a session kept (`seen`) is about the folder's present change (`switch`): the same
    generation and account, and the same epoch id. A history written anew can repeat a generation, an
    account and, with a clock set back or held, a time; never the id. A kept state or a record with no
    id matches nothing."""
    return (switch.get("account") == now_on and (seen.get("gen"), seen.get("to")) == (switch.get("gen"), now_on)
            and _epoch(switch) is not None and seen.get("epoch") == _epoch(switch))


def _confirmed_for(seen: dict, switch: dict, now_on: str) -> Optional[float]:
    """When the session was confirmed on the folder's present change: what it kept is of this change
    (_of_this_change), and, a second condition of its own, the confirmation is not older than the
    change. Else None."""
    at, since = _number(seen.get("confirmed")), _number(switch.get("since"))
    return at if _of_this_change(seen, switch, now_on) and at is not None and since is not None and at >= since else None


def _adoption(seen: dict) -> dict:
    """What a session kept when it was adopted (_adopted): {} when it was not, or it cannot be read."""
    kept = seen.get("adopted") if isinstance(seen, dict) else None
    whole = isinstance(kept, dict) and _number(kept.get("at")) is not None and all(
        isinstance(kept.get(k), str) and kept[k] for k in _LAUNCH_IDS)
    return kept if whole else {}


def _adopted(record: dict, seen: dict) -> dict:
    """The launch record a session is judged by. One written before launches kept the ids of the switch
    record they found is adopted once by the session itself (observe_session_use): it is judged as if
    it had found the history, lineage and entry there at that moment, and as if its folder's sign-in
    had changed then. Nothing before that moment is taken as known, and adoption confirms nothing."""
    kept = _adoption(seen)
    if not kept or any(isinstance(record.get(k), str) for k in _LAUNCH_IDS):
        return record
    return {**record, **{k: kept[k] for k in _LAUNCH_IDS}, "adopted_at": _number(kept["at"])}


def _adoptable(record: dict, seen: dict, switch: dict, history: Optional[dict]) -> bool:
    """Whether a session may be adopted now: its launch kept no id, it was not adopted before, and
    neither the switch record's history nor its folder's entry was lost and written anew."""
    return (not any(isinstance(record.get(k), str) for k in _LAUNCH_IDS) and "adopted" not in seen
            and isinstance(history, dict) and isinstance(history.get("id"), str) and not history.get("lost")
            and not history.get("unread") and not switch.get("lost") and not switch.get("unread")
            and _epoch(switch) is not None and _lineage(switch) is not None)


def _changed_under(record: dict, launched: str, now_on: str, switch: Optional[dict],
                   history: Optional[dict] = None) -> Optional[float]:
    """When the sign-in of a running session's folder last changed under it, None when it has not:
    the folder still reads as the launch account and no change was recorded after the launch. A change
    first recorded after the launch counts even when the launch already read the new account: whether
    another account was read between is not known. One not yet in `switch` is dated by nothing: infinity.

    A dated change is one the session can be confirmed after, and that is only so within one intact
    history of the switch record (`history`, _history_seen), told by identity and never by a clock: the
    launch must have found this very history (`history_epoch`). A launch that found another one, or
    one whose record has since vanished, or a history that began with a record written anew and that
    the launch did not find, is a change of no known time, whatever the accounts say. A launch that
    kept no id knows nothing of before. It is unchanged only at first sight, while its folder has no
    entry at all; once there is one it is unknown until the session adopts it (_adopted), and from then
    changed no earlier than its adoption, also when the folder reads as the launch account. The folder's own entries carry a lineage in
    the same way (_lineage): an entry written anew for this folder alone ends it, and a later ordinary
    change does not bring it back."""
    since = _changed_as_launched(record, launched, now_on, switch, history)
    if any(isinstance(record.get(k), str) for k in _LAUNCH_IDS[:2]) and "adopted_at" not in record:
        return since
    # A launch that kept no id knows nothing of before: once its folder has an entry it is never unchanged.
    adopted = _number(record.get("adopted_at"))
    if adopted is None:
        return float("inf") if switch else since
    return max(adopted, since or 0.0)


def _changed_as_launched(record: dict, launched: str, now_on: str, switch: Optional[dict],
                         history: Optional[dict] = None) -> Optional[float]:
    """_changed_under for a launch record taken at its word."""
    switch = switch if isinstance(switch, dict) else {}
    at, since = _number(record.get("at")) or 0.0, _number(switch.get("since"))
    if switch and (switch.get("unread") or switch.get("account") != now_on):
        return float("inf")
    kept = record.get("history_epoch")
    if history is None:
        if isinstance(kept, str):
            return float("inf")  # the record it was launched under is gone
        same = True  # none then, none now: a first sight
    elif history.get("unread"):
        return float("inf")
    else:
        same = isinstance(history.get("id"), str) and kept == history["id"]
        if not same and (isinstance(kept, str) or history.get("lost")):
            return float("inf")
    if not switch and isinstance(record.get("switch_lineage"), str):
        return float("inf")  # the entry it was launched under is not there: unknown until it is written anew
    if switch:
        # The same for the folder's own entries: one written anew starts a lineage the launch did not find.
        line = record.get("switch_lineage")
        if _lineage(switch) is not None and isinstance(line, str) and line != _lineage(switch):
            return float("inf")
        same = same and _lineage(switch) is not None and line == _lineage(switch)
    found = _epoch(switch) is not None and record.get("switch_epoch") == _epoch(switch)
    if switch.get("lost"):
        return None if found and launched == now_on else float("inf")
    # By identity where the launch kept one: another record than the one it found is a change since.
    another = isinstance(record.get("switch_epoch"), str) and not found
    later = bool(switch) and int(switch.get("gen") or 0) >= 1 and since is not None and (since > at or another)
    if launched == now_on and not later:
        return None
    return max(at, since) if since is not None and same else float("inf")


def _signin_use(workspace: Path, seat: Optional[str]) -> tuple:
    """(was on, now_on, HELD|PENDING|LIKELY|None) for the core (or worker `seat`): the account it was
    on before its folder's sign-in changed under it, the one the folder is signed in to, and how far
    the session is from being confirmed there (None: it is, or nothing changed). With no launch on
    record the last two are None. Raises Unread when the launch record or the folder's sign-in is
    there and cannot be read."""
    record = _launch_record(workspace, seat)
    if record.get("unread"):
        raise Unread("launch record")
    launched, folder = _record_account(record), _record_folder(record, seat)
    if not launched or not folder:
        return launched, None, None
    now_on = _folder_account(folder)
    if not now_on:
        return launched, None, None
    if stored_signin(folder):
        return launched, now_on, HELD if now_on != launched else None
    switch = _switch_seen(workspace, folder) or {}
    seen = _seen_use(workspace, seat, record)
    if _changed_under(_adopted(record, seen), launched, now_on, switch, _history_seen(workspace)) is None:
        return now_on, now_on, None
    current = _of_this_change(seen, switch, now_on)
    if _confirmed_for(seen, switch, now_on) is not None:
        return now_on, now_on, None
    was = (switch.get("from") if switch.get("account") == now_on else switch.get("account")) or launched
    return was, now_on, LIKELY if current and int(seen.get("grown") or 0) >= 2 else PENDING


def _still_open(left, now: float) -> dict:
    """The kept window resets that have not passed: only those tell two accounts' readings apart."""
    return {k: v for k, v in left.items() if isinstance(v, (int, float)) and v > now} if isinstance(left, dict) else {}


def _other_windows(left: dict, resets: dict) -> Optional[bool]:
    """Whether a reading's `resets` are another account's than the kept windows' (`left`): True when a
    window both report differs by more than RESET_SLACK_S, False when none does, None when they share
    no window. A window either side lacks says nothing."""
    apart = [abs(resets[k] - v) > RESET_SLACK_S for k, v in left.items() if k in resets]
    return any(apart) if apart else None


def _recorded_windows(workspace: Path, account: str, now: float) -> dict:
    """{window: resets_at} the quota record keeps for `account`'s own entry, only those still open;
    {} when there is no record or no such entry. Raises (Unread, OSError, ValueError) when the record
    is there and cannot be read: a contradiction that cannot be checked is not the absence of one."""
    try:
        data = json.loads(status_read_path("quota-state.json", Path(workspace)).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise Unread("quota record")
    held = data.get("accounts")
    entry = held.get(account) if isinstance(held, dict) else None
    if not isinstance(entry, dict):
        return {}
    return _still_open({name: qa.parse_when(entry.get(f"resets_at_{short}")) for name, short in _RECORD_WINDOWS}, now)


def reading_bound(transcript, bound: float) -> Optional[bool]:
    """Whether what a session shows now can be tied to a request that started at or after `bound`: the
    last served reply in its transcript names the newest request the transcript records as started, and
    that one started then. False when the newest is unanswered or an older one answered last. None when
    the transcript records no request start, or cannot be read: nothing ties a reading to its request."""
    try:
        path = Path(str(transcript))
        lines = _transcript_tail(path, path.stat().st_size, TRANSCRIPT_TAIL_BYTES)
    except (OSError, ValueError, TypeError):
        return None
    starts, newest, answered = {}, None, None
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        if entry.get("type") == "api-request":
            at = qa.parse_when(entry.get("timestamp"))
            if at is not None and isinstance(entry.get("id"), str):
                starts[entry["id"]], newest = at, entry["id"]
        elif entry.get("type") == "assistant" and _served_turn(entry):
            answered = entry.get("requestRef")
    if newest is None:
        return None
    return answered == newest and starts[newest] >= bound


def _turn_prompt(entry: dict) -> bool:
    """Whether a transcript entry is a prompt that begins a turn: a user entry that is not a tool's
    result, the CLI's own note, or a compaction's summary."""
    msg = entry.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("isSidechain"):
        return False
    return isinstance(content, str) or (isinstance(content, list) and not any(
        isinstance(part, dict) and part.get("type") == "tool_result" for part in content))


def limit_failure_turn(transcript) -> Optional[tuple]:
    """(when it was written, when its turn began) for the usage-limit failure that stands at the end
    of a session's transcript, by the failure entry's own parent chain back to the prompt that began
    its turn. None when no limit failure stands there (none, or a served reply came after it), the
    transcript cannot be read, or the chain does not reach a prompt within TURN_SCAN_STEPS: then nothing
    ties it to a turn. The file is read as it stood at entry; what is appended meanwhile is not."""
    try:
        path = Path(str(transcript))
        size = path.stat().st_size
    except (OSError, ValueError, TypeError):
        return None
    for span in TURN_SCAN_STEPS:
        try:
            lines = _transcript_tail(path, size, span)
        except OSError:
            return None
        nodes, failure = {}, None
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("isSidechain"):
                continue
            if _served_turn(entry):
                failure = None  # served since: no limit stands
            if not isinstance(entry.get("uuid"), str):
                continue
            nodes[entry["uuid"]] = (entry.get("parentUuid"), _turn_prompt(entry), qa.parse_when(entry.get("timestamp")))
            if entry.get("isApiErrorMessage") and entry.get("error") == "rate_limit":
                failure = entry["uuid"]
        if failure is None:
            return None
        at, cur, walked = nodes[failure][2], nodes[failure][0], {failure}
        while isinstance(cur, str) and cur in nodes and cur not in walked:
            walked.add(cur)
            parent, prompt, began = nodes[cur]
            if prompt:
                return (at, began) if at is not None and began is not None else None
            cur = parent
        if span >= size or not isinstance(cur, str) or cur in walked:
            return None  # the whole file as it stood was read, or the chain ends or loops before any prompt
    return None  # the chain runs further back than may be read: unknown, never a partial answer


def _left_out(workspace: Path, seen: dict, now_on: str, resets: dict, now: float) -> Optional[set]:
    """Which windows of a reading are not known to be the folder's account's, each decided by its own
    evidence and never by another window's. A window that account has on record must end at the same
    time: one that does not makes the whole reading another account's (None). A window it has none on
    record for is left out while it still ends when this session's did before the change: it may be
    the account left's. Agreement in one window says nothing for another, and no percentage is looked at."""
    known, before = _recorded_windows(workspace, now_on, now), _still_open(seen.get("before"), now)
    out = set()
    for name, reset in resets.items():
        if name in known:
            if abs(reset - known[name]) > RESET_SLACK_S:
                return None
        elif name in before and abs(reset - before[name]) <= RESET_SLACK_S:
            out.add(name)
    return out


def _contradicted(workspace: Path, seen: dict, now_on: str, resets: dict, now: float) -> bool:
    """Whether nothing of a reading can be filed under the folder's account (_left_out): a window ends
    at another time than that account's own, or every window it shows is left out. Only ever blocks."""
    out = _left_out(workspace, seen, now_on, resets, now)
    return out is None or (bool(resets) and out == set(resets))


def observe_session_use(workspace: Path, status, env=None, now: Optional[float] = None) -> None:
    """Called with each status line input of the session `env` describes, whose folder holds no stored
    sign-in file. Such a session is on whatever account its folder is signed in to. After that sign-in
    changes under it (observe_switch) nothing it reports counts until it is confirmed there: the folder
    has read the same for MOVE_SETTLE_S, its transcript ties what it shows to a request that started
    after that (reading_bound), and the reading is not contradicted (_contradicted).
    Finished requests alone confirm nothing, and neither does any window a reading shows. A transcript
    that records no request starts leaves the session unconfirmed. Every change starts over. Never raises."""
    try:
        known, seat = session_seat(env)
        if not known:
            folder = (os.environ if env is None else env).get("CLAUDE_CONFIG_DIR")
            observe_switch(workspace, folder, None, now)  # so a change is on record for readers with no seat
            return
        record = _launch_record(workspace, seat)
        launched, folder = _record_account(record), _record_folder(record, seat)
        if not launched or not folder:
            # No launch to judge by: the change is still put on record, for the check made without one.
            observe_switch(workspace, (os.environ if env is None else env).get("CLAUDE_CONFIG_DIR"), None, now)
            return
        if stored_signin(folder):
            return
        now = time.time() if now is None else now
        switch = observe_session_switch(workspace, seat, now)
        if not switch:
            return
        spent, resets = requests_from_statusline(status), resets_from_statusline(status)
        seen, history = _seen_use(workspace, seat, record), _history_seen(workspace)
        adopting = _adoptable(record, seen, switch, history)
        if adopting:
            seen = {**seen, "adopted": {"history_epoch": history["id"], "switch_lineage": _lineage(switch),
                                        "switch_epoch": _epoch(switch), "at": now}}
        since = _changed_under(_adopted(record, seen), launched, switch["account"], switch, history)
        new, kept = dict(seen), seen.get("requests_ms")
        if since is None:
            new = {"launched_at": record.get("at"), "filed": resets or seen.get("filed") or {}}
        else:
            stale = _number(seen.get("confirmed")) is not None and _confirmed_for(seen, switch, switch["account"]) is None
            if not _of_this_change(seen, switch, switch["account"]) or stale:
                # What it showed while on an account is that account's; a change that was never confirmed keeps it.
                before = seen.get("filed") if "gen" not in seen or seen.get("confirmed") is not None else seen.get("before")
                if switch.get("from") in (None, switch["account"]) and "gen" in seen:
                    before = {}  # a history written anew: what it showed may be this same account's
                if adopting and launched != switch["account"]:
                    before = _recorded_windows(workspace, launched, now)  # what its launch account's entry shows
                new, kept = {"launched_at": record.get("at"), "gen": switch["gen"], "to": switch["account"],
                             "epoch": switch.get("epoch"), "requests_ms": spent, "grown": 0,
                             "before": _still_open(before, now)}, None
            grew = spent is not None and kept is not None and spent > kept
            if spent is not None and spent != kept:
                # A smaller total is a new conversation's: counted from there, never as a request.
                new.update(requests_ms=spent, grown=int(new.get("grown") or 0) + grew)
            clear = not _contradicted(workspace, new, switch["account"], resets, now)
            out = (_left_out(workspace, new, switch["account"], resets, now) or set()) if clear else set()
            resets = {k: v for k, v in resets.items() if k not in out}
            if _number(new.get("confirmed")) is not None:
                if clear and resets:
                    new["filed"] = resets
            elif now - since >= MOVE_SETTLE_S and clear and reading_bound(_transcript(status), since + MOVE_SETTLE_S):
                new.update(confirmed=now, filed=resets)
        if "adopted" in seen:
            new["adopted"] = seen["adopted"]
        path = _transcript(status) or seen.get("transcript")
        if isinstance(path, str) and path:
            new["transcript"] = path  # where a limit this session shows is looked up (limit_failure_turn)
        if new != seen or adopting:
            write_status(_seat_file(SIGNIN_USE_FILE, seat), new, workspace=Path(workspace))
    except (OSError, ValueError, TypeError):
        pass


def _transcript(status):
    return status.get("transcript_path") if isinstance(status, dict) else None


def _confirmed_use(workspace: Path, seat: Optional[str]) -> tuple:
    """(kept state, folder's account, when its sign-in last changed) for a session confirmed on the
    account its folder changed to under it; ({}, None, None) for any other, and unread."""
    record = _launch_record(workspace, seat)
    launched, folder = _record_account(record), _record_folder(record, seat)
    now_on = account_fingerprint(folder) if launched and folder and not record.get("unread") else None
    if not now_on or stored_signin(folder):
        return {}, None, None
    switch = _switch_seen(workspace, folder) or {}
    seen = _seen_use(workspace, seat, record)
    if _confirmed_for(seen, switch, now_on) is None:
        return {}, None, None
    return seen, now_on, _changed_under(_adopted(record, seen), launched, now_on, switch, _history_seen(workspace))


def moved_at(workspace: Path, seat: Optional[str] = None) -> Optional[float]:
    """When the core (or worker `seat`) was confirmed on the account its folder's sign-in changed to
    under it, during this launch; None when nothing changed under it, it is not confirmed, or unread."""
    return _number(_confirmed_use(workspace, seat)[0].get("confirmed"))


def session_moved_at(workspace: Path, env=None) -> Optional[float]:
    """moved_at for the session `env` describes (session_seat); None for any other session."""
    known, seat = session_seat(env)
    return moved_at(workspace, seat) if known else None


def _untracked_since(workspace: Path, env) -> tuple:
    """(folder's account, when its sign-in last changed) for a session that is neither the core nor a
    pool worker; the time is None when no change of that folder is on record, infinity when unread."""
    folder = (os.environ if env is None else env).get("CLAUDE_CONFIG_DIR")
    switch = _switch_seen(workspace, folder) or {}
    now_on = _folder_account(folder) if folder else None
    if switch.get("unread") or (switch and switch.get("account") != now_on):
        return now_on, float("inf")
    return now_on, (float(switch.get("since") or 0) if int(switch.get("gen") or 0) >= 1 else None)


def _judged(workspace: Path, known: bool, seat: Optional[str], env) -> tuple:
    """(folder's account, when its sign-in last changed for this session, what the session kept) for the
    checks below; the time is None when nothing changed. A session with a launch on record is judged
    by it; one with no seat, or with a seat and no launch on record, by its folder's recorded changes.
    Raises Unread when a launch record, or the sign-in of a folder, is there and cannot be read."""
    record = _launch_record(workspace, seat) if known else {}
    if record.get("unread"):
        raise Unread("launch record")
    launched, folder = _record_account(record), _record_folder(record, seat)
    if not known or not launched or not folder:
        return (*_untracked_since(workspace, env), {})
    now_on = _folder_account(folder)
    if not now_on or stored_signin(folder):
        return now_on, None, {}
    seen = _seen_use(workspace, seat, record)
    since = _changed_under(_adopted(record, seen), launched, now_on, _switch_seen(workspace, folder),
                           _history_seen(workspace))
    return now_on, since, seen


def _limit_tied(since: Optional[float], transcript) -> bool:
    """Whether the limit standing in `transcript` can only be the folder's account's: nothing changed
    under the session (`since` None), or the failure's own turn began after the settle period, so every
    request of that turn started under the folder's present sign-in. The failure is judged by its own
    entry, never by when it is looked at: one from an earlier turn stays untied however late it is seen."""
    if since is None:
        return True
    turn = limit_failure_turn(transcript) if math.isfinite(since) else None
    return turn is not None and turn[1] >= since + MOVE_SETTLE_S


def limit_attributable(workspace: Path, seat: Optional[str] = None, transcript=None) -> bool:
    """Whether a usage limit the core (or worker `seat`) shows can be counted against one account
    (_limit_tied; `transcript` defaults to the one its status line last named). If not, the session is
    held and its owner told, and no account is marked limited or moved away from. What cannot be read
    is not attributable."""
    try:
        _now_on, since, seen = _judged(workspace, True, seat, None)
        return _limit_tied(since, transcript or seen.get("transcript"))
    except (OSError, ValueError, TypeError):
        return False


HOLD = ("hold",)


def filing_decision(workspace: Path, status=None, env=None, now: Optional[float] = None, transcript=None) -> tuple:
    """The one decision on what a session reports, made once and compared again at the write:
    HOLD (file nothing), or ("file", the account it is bound to (its launch account under a stored
    sign-in, else its folder's; None only when no account is known), what it was made against, the
    windows to leave out). With `status` it decides a
    reading (reading_bound, _left_out); without, a usage limit (_limit_tied, in `transcript`). "Reject"
    and "leave nothing out" are never the same answer, and what cannot be read is HOLD. What it was
    made against is the launch, the folder's account, its entry in the switch record (generation, id,
    lineage), the record's history and the session's own confirmation: any of them changing between
    the decision and the write makes the two decisions differ."""
    try:
        now = time.time() if now is None else now
        known, seat = session_seat(env)
        now_on, since, seen = _judged(workspace, known, seat, env)
        record = _launch_record(workspace, seat) if known else {}
        folder = _record_folder(record, seat) if known and _record_account(record) else None
        folder = folder or (os.environ if env is None else env).get("CLAUDE_CONFIG_DIR")
        entry = _switch_seen(workspace, folder) or {}
        against = (record.get("at"), _record_account(record), now_on, entry.get("gen"), _epoch(entry),
                   _lineage(entry), (_history_seen(workspace) or {}).get("id"), seen.get("epoch"),
                   seen.get("confirmed"), _adoption(seen).get("at"))
        if since is None:  # a stored sign-in keeps the session on its launch account
            held = bool(folder) and bool(_record_account(record)) and stored_signin(folder)
            return ("file", _record_account(record) if held else now_on, against, ())
        if not now_on:
            return HOLD
        if status is None:
            return ("file", now_on, against, ()) if _limit_tied(since, transcript or seen.get("transcript")) else HOLD
        if reading_bound(_transcript(status), since + MOVE_SETTLE_S) is not True:
            return HOLD
        resets = resets_from_statusline(status)
        out = _left_out(workspace, seen, now_on, resets, now)
        if out is None or (resets and out == set(resets)):
            return HOLD
        return ("file", now_on, against, tuple(sorted(out)))
    except (OSError, ValueError, TypeError):
        return HOLD


def account_in_use(workspace: Path, seat: Optional[str] = None) -> Optional[str]:
    """The account the running core (or worker `seat`) makes its requests on: the one it was launched
    with while its folder holds a stored sign-in file, else the one its folder is signed in to. None
    when its launch record or its folder's sign-in cannot be read. Digests only."""
    launched = running_account(workspace, seat)
    try:
        was, now_on, how = _signin_use(workspace, seat)
    except Unread:
        return None
    return (was if how == HELD else now_on) or launched


def limit_account(workspace: Path, seat: Optional[str] = None) -> Optional[str]:
    """The account a usage limit the core (or worker `seat`) shows now counts against: its folder's
    once the session is confirmed or LIKELY there, was launched on it, or the limit is tied to a turn
    begun after the change settled (limit_attributable); else the one it was on. None when its launch
    record or its folder's sign-in cannot be read. Digests only."""
    try:
        on, now_on, how = _signin_use(workspace, seat)
    except Unread:
        return None
    theirs = how in (None, LIKELY) or now_on == on or now_on == running_account(workspace, seat)
    return now_on if now_on and (theirs or (how != HELD and limit_attributable(workspace, seat))) else on


def between_accounts(workspace: Path, seat: Optional[str] = None) -> Optional[bool]:
    """Whether the core (or worker `seat`) is PENDING or LIKELY: its folder's sign-in changed under it
    and the session is not confirmed there yet, so no account's numbers are its own for certain.
    None when that cannot be read: neither yes nor no."""
    try:
        return _signin_use(workspace, seat)[2] in (PENDING, LIKELY)
    except Unread:
        return None


def folder_change(workspace: Path, seat: Optional[str] = None) -> Optional[dict]:
    """What the folder's present sign-in change is, as the filing decision binds it (account, generation,
    time, epoch id, lineage, the switch record's history id), when the core (or worker `seat`) is not
    confirmed on it yet (between_accounts); None otherwise and for anything unread. Read only, digests
    only: nothing is filed or decided from it, a display only compares it again at the moment of sending."""
    try:
        record = _launch_record(workspace, seat)
        _, now_on, state = _signin_use(workspace, seat)
        if state not in (PENDING, LIKELY) or not now_on:
            return None
        switch = _switch_seen(workspace, _record_folder(record, seat)) or {}
        since, gen = _number(switch.get("since")), switch.get("gen")
        if switch.get("account") != now_on or since is None or not isinstance(gen, int):
            return None  # the change on record is not for the account the folder reads as now
        history = (_history_seen(workspace) or {}).get("id")
        return {"account": now_on, "gen": gen, "since": since, "epoch": _epoch(switch),
                "lineage": _lineage(switch), "history": history}
    except Exception:  # noqa: BLE001 - unread is no reading
        return None


def windows_apart(one, other, now: float) -> bool:
    """Whether two {window: resets_at} readings show a still-open window ending over RESET_SLACK_S
    apart: they are two accounts' readings. False when they share no open window."""
    return _other_windows(_still_open(one, now), _still_open(other, now)) is True


def session_account_change(workspace: Path, env=None) -> Optional[tuple]:
    """(was on, now_on, HELD|PENDING|LIKELY) when the session `env` describes (session_seat) is held on
    another account than its folder's, or is not yet confirmed on the one its folder changed to; None
    once it is, and for anything unread. Digests only."""
    known, seat = session_seat(env)
    if not known:
        return None
    use = _signin_use(workspace, seat)
    return use if use[2] else None


def restart_seat_on_account_change(workspace: Path, seat: str, command: Optional[list],
                                   now: Optional[float] = None, spawn=None) -> bool:
    """Start `command` (the restart the seat's pool injected) when seat_switch_due() names a switch or
    seat_account_change() an account, and a try is due. The try is recorded first: one that cannot be counted is not started,
    so a failing restart is bounded. True when a restart was started."""
    now = time.time() if now is None else now
    workspace = Path(workspace)
    to = (seat_switch_due(workspace, seat, now) or seat_account_change(workspace, seat, now)) if command else None
    if not to:
        return False
    launched = _launch_record(workspace, seat).get("at")
    name = _seat_file(SEAT_RESTART_FILE, seat)
    try:
        tried = json.loads(status_read_path(name, workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        tried = {}
    # Counted per launch and per new account: a restarted seat, or a third account, starts afresh.
    if not isinstance(tried, dict) or tried.get("to") != to or tried.get("launched") != launched:
        tried = {}
    tries, next_at = int(tried.get("tries") or 0), tried.get("next_at")
    if tries >= SEAT_RESTART_MAX or (isinstance(next_at, (int, float)) and now < next_at):
        return False
    try:
        write_status(name, {**tried, "to": to, "launched": launched, "tries": tries + 1,
                            "next_at": now + SEAT_RESTART_RETRY_S * 2 ** tries}, workspace=workspace)
    except OSError:
        return False
    return bool((spawn or _spawn_relaunch)(workspace, {"command": list(command)}, None))


SEAT_WAITING_FILE = "core-seat-menu-waiting.json"
#: A held seat still on its usage-limit menu this long after its account moved gets one card (note_seat_waiting).
SEAT_WAITING_CARD_S = 60.0


def seat_move_due(workspace: Path, seat: str, now: Optional[float] = None) -> Optional[str]:
    """What the held worker `seat` is owed a move for: the key of the switch (seat_switch_due) or the account
    its folder is signed in to now (seat_account_change); None when neither. Read-only."""
    return (seat_switch_due(workspace, seat, now) or seat_account_change(workspace, seat, now)) if seat else None


def _seat_waiting(workspace: Path, seat: str) -> dict:
    try:
        got = json.loads(status_read_path(_seat_file(SEAT_WAITING_FILE, seat), Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def note_seat_waiting(workspace: Path, seat: str, to: str, now: Optional[float] = None) -> float:
    """When `seat` was first found waiting on its limit screen, kept until it leaves that screen (the
    key of its move changing after the switch is no longer fresh does not restart it). A record that cannot
    be kept gives `now`."""
    now = time.time() if now is None else now
    got = _seat_waiting(workspace, seat)
    since = got.get("since")
    if isinstance(since, (int, float)) and not isinstance(since, bool) and since <= now + 60:
        return float(since)
    try:
        write_status(_seat_file(SEAT_WAITING_FILE, seat), {"to": to, "since": now}, workspace=Path(workspace))
    except (OSError, ValueError):
        pass
    return now


def seat_carded(workspace: Path, seat: str) -> bool:
    """Whether the stuck-screen card for the seat's present wait was made (open or closed)."""
    return _seat_waiting(workspace, seat).get("carded") is True


SEAT_CARD_RETRY_S = 30.0


def seat_card_due(workspace: Path, seat: str, now: float) -> bool:
    """Whether the stuck-screen card should be tried now: not made yet, and the last try (a post that
    failed, or another card for the seat then open) at least SEAT_CARD_RETRY_S ago."""
    got = _seat_waiting(workspace, seat)
    tried = got.get("tried")
    if got.get("carded") is True:
        return False
    return not (isinstance(tried, (int, float)) and not isinstance(tried, bool) and 0 <= now - tried < SEAT_CARD_RETRY_S)


def note_seat_card_tried(workspace: Path, seat: str, now: float) -> None:
    """Keep when the card was last tried and not made, so the next try waits."""
    got = _seat_waiting(workspace, seat)
    if not got:
        return
    try:
        write_status(_seat_file(SEAT_WAITING_FILE, seat), {**got, "tried": now}, workspace=Path(workspace))
    except (OSError, ValueError):
        pass


def mark_seat_carded(workspace: Path, seat: str) -> None:
    """Keep that the card was made: a closed one does not come back until the seat leaves the screen."""
    got = _seat_waiting(workspace, seat)
    if not got:
        return
    try:
        write_status(_seat_file(SEAT_WAITING_FILE, seat), {**got, "carded": True}, workspace=Path(workspace))
    except (OSError, ValueError):
        pass


def clear_seat_waiting(workspace: Path, seat: str) -> None:
    """The seat is off its limit screen: nothing is waiting any more. Never raises."""
    try:
        from workspace_default import status_path
        status_path(_seat_file(SEAT_WAITING_FILE, seat), Path(workspace)).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def refund_seat_restart(workspace: Path, seat: str) -> None:
    """A try the seat's pool skipped before touching anything is not spent; its wait still stands,
    so the next one is no sooner. Never raises."""
    try:
        name = _seat_file(SEAT_RESTART_FILE, seat)
        tried = json.loads(status_read_path(name, Path(workspace)).read_text(encoding="utf-8"))
        skips = int(tried.get("skips") or 0) if isinstance(tried, dict) else SEAT_RESTART_MAX_SKIPS
        if skips < SEAT_RESTART_MAX_SKIPS and int(tried.get("tries") or 0) > 0:
            write_status(name, dict(tried, tries=int(tried["tries"]) - 1, skips=skips + 1),
                         workspace=Path(workspace))
    except (OSError, ValueError, TypeError):
        pass


def release_pane_hold(workspace: Path, now: Optional[float] = None,
                      seat: Optional[str] = None) -> Optional[dict]:
    """Lift a hold a live core's limit screen caused, once that core is idle or working again. For the
    core a release just let out, note when the provider serves it: the gate does not run while it runs."""
    now = time.time() if now is None else now
    hold = read_hold(workspace, seat)
    if not seat and _awaiting_resume(hold, now):
        rec = qa.read_quota_record(workspace, now)
        quota, account = (rec.payload if rec else None), hold.get("account")
        if _served_after(quota if account else qa.trusted_record(quota), hold, account):
            _write_hold(workspace, dict(hold, resumed_at=now), seat)
        return None
    if not hold or hold.get("status") != "held" or hold.get("source") != PANE_SOURCE:
        return None
    return clear(workspace, now, by=PANE_SOURCE, mirror=False, seat=seat, expect=hold)


# ---- the owner's way out while the core is down -----------------------------

# The whole message must be the action, so a sentence that mentions it is never one.
_SWITCH = re.compile(r"^(?:please\s+)?(?:switch|change)\s+(?:the\s+core\s+)?(?:model\s+)?to\s+"
                     r"(sonnet|haiku|opus|fable)\s*[.!]?$", re.I)
_RETRY = re.compile(r"^(?:please\s+)?retry(?:\s+now)?\s*[.!]?$", re.I)


def _quotes_notice(reply: dict, hold: dict, agent: Optional[str]) -> bool:
    """Whether a quoted message is the notice this incident sent: its opening line, from the agent."""
    first = hold.get("notice_line")
    if not agent or not first or str(reply.get("sender") or "").strip() != agent.strip():
        return False
    flat = lambda t: " ".join(str(t).split())
    return flat(first) in flat(reply.get("body") or "")


def _quotes_seat(reply: dict, hold: dict, agent: Optional[str]) -> bool:
    """Whether a quoted message is from the agent and names this hold's worker seat (its card)."""
    seat = hold.get("seat")
    if not seat or not agent or str(reply.get("sender") or "").strip() != agent.strip():
        return False
    return seat in str(reply.get("body") or "")


def _taps_own_card(text: str, workspace: Path, hold: dict) -> bool:
    """Whether, under the core's own hold, the message is the owner's tap on a live card this agent posted,
    in its room, on words that card offered (the quota card's Retry): that card has no notice line to quote."""
    if hold.get("seat"):
        return False
    try:
        import agent_card
        headers, said = agent_card.reply_words(text)
        if not agent_card.click_tagged(headers):
            return False
        verdict = agent_card.click_verdict(headers, said, workspace, agent_card.lane_owner(workspace))
    except Exception:  # noqa: BLE001 - an unreadable tap never acts
        return False
    return verdict.verdict == agent_card.WORDS


def _owner_action(path: Path, workspace: Path, hold: Optional[dict] = None,
                  sole: bool = True) -> Optional[tuple]:
    """("switch", model) or ("retry", None) for an owner's bare reply, else None.
    Given `hold`, a quoted reply counts only when it quotes that hold's notice (or a worker's
    card), from the agent; an unquoted one only when `sole`, no other hold being in force."""
    from local_task_protocol import canonical_access_tier, reply_action_text, sender_words, split_reply_context
    from policy.egress.result import resolve_access_tier
    from task_envelope import attested_task_headers
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if resolve_access_tier(path) != "owner":
        return None
    parsed = attested_task_headers(text, workspace)
    # A gateway file states its tier after `task:`, so it counts only when its envelope verifies.
    if (parsed.headers.get("task_layout") or "").strip() == "mid" and \
            canonical_access_tier(parsed.headers.get("access_tier") or "") != "owner":
        return None
    words = sender_words(parsed)
    if hold is not None:
        reply = split_reply_context(words)[0]
        agent = parsed.headers.get("receiving_instance")
        if reply is None and not sole:
            return None
        if reply is not None and not (_quotes_notice(reply, hold, agent) or _quotes_seat(reply, hold, agent)
                                      or _taps_own_card(text, workspace, hold)):
            return None
    body = reply_action_text(words)
    m = _SWITCH.match(body)
    if m:
        return ("switch", m.group(1).lower())
    return ("retry", None) if _RETRY.match(body) else None


def _refusal(path: Path, workspace: Path, hold: dict, sole: bool) -> Optional[str]:
    """Why an exact "switch"/"retry" reply is not this seat's to act on: "not-owner" or
    "ambiguous" (unquoted while several holds are in force); None for any other message."""
    from local_task_protocol import canonical_access_tier, reply_action_text, sender_words, split_reply_context
    from policy.egress.result import resolve_access_tier
    from task_envelope import attested_task_headers
    try:
        parsed = attested_task_headers(path.read_text(encoding="utf-8", errors="replace"), workspace)
    except OSError:
        return None
    words = sender_words(parsed)
    body = reply_action_text(words)
    if not (_SWITCH.match(body) or _RETRY.match(body)):
        return None
    if resolve_access_tier(path) != "owner" or (
            (parsed.headers.get("task_layout") or "").strip() == "mid"
            and canonical_access_tier(parsed.headers.get("access_tier") or "") != "owner"):
        return "not-owner"
    return "ambiguous" if split_reply_context(words)[0] is None and not sole else None


def _task_time(path: Path) -> Optional[float]:
    from datetime import datetime
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("timestamp:"):
                return datetime.fromisoformat(line.split(":", 1)[1].strip().replace("Z", "+00:00")).timestamp()
            if line.startswith("task:"):
                break
    except (OSError, ValueError):
        return None
    return None


def _audit(workspace: Path, path: Path, seat: Optional[str], action, result: str, now: float) -> None:
    """One line per action or refusal in <workspace>/logs: who, what, which seat, what came of it.
    Ids only: the sender's id and tier, never the message text."""
    from task_envelope import attested_task_headers
    try:
        head = attested_task_headers(path.read_text(encoding="utf-8", errors="replace"), workspace).headers
    except (OSError, ValueError):
        head = {}
    kind, model = action if action else (None, None)
    rec = {"at": int(now), "task": path.stem, "who": head.get("sender_id") or head.get("user_id") or None,
           "tier": head.get("access_tier") or None, "seat": seat or "core", "action": kind,
           "model": model, "result": result}
    try:
        logs = Path(workspace) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        with open(logs / AUDIT_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    except OSError:
        pass


def _acted(workspace: Path) -> list:
    try:
        data = json.loads(status_read_path(ACTED_FILE, Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [t for t in data.get("tasks") or [] if isinstance(t, str)] if isinstance(data, dict) else []


def _record_acted(workspace: Path, task: str) -> None:
    write_status(ACTED_FILE, {"tasks": (_acted(workspace) + [task])[-ACTED_MAX:]}, workspace=Path(workspace))


def _recorded_actions(hold: Optional[dict]) -> list:
    acts = (hold or {}).get("actions") or []
    return [a for a in acts if isinstance(a, dict) and isinstance(a.get("task"), str)]


_STEPS = ("answered", "lifted", "archived")


#: A dispatched restart whose child has not said it started by then never started.
DISPATCH_GRACE_S = 60.0


def _done(entry: dict) -> bool:
    """Every step of a recorded action has landed; a relaunch is done once its outcome is recorded."""
    return all(entry.get(step) for step in _STEPS) and ("relaunch" not in entry or "relaunched" in entry)


def _mark(workspace: Path, task: str, step: str, seat: Optional[str] = None, value=True) -> None:
    """Persist one finished step of a recorded action; the record, not a file, says it is done."""
    def marked(hold: dict) -> dict:
        acts = _recorded_actions(hold)
        for act in acts:
            if act["task"] == task:
                act[step] = value
        return dict(hold, actions=acts)
    _amend_hold(workspace, seat, marked)


def _finish(workspace: Path, entry: dict, now: float, relaunch: Optional[dict] = None,
            seat: Optional[str] = None) -> None:
    """Complete a recorded action from its record alone: answer, lift, archive, relaunch, each
    marked done in the record as it lands, so a replay skips it and never answers a second time.
    Without `relaunch` (the launcher's gate) the core is starting anyway, so none is spawned."""
    import local_record
    from local_task_protocol import find_result
    task = entry["task"]
    if not entry.get("answered"):
        # Unmarked means a crash may have hit after the write: a copy live or archived is that write.
        if find_result(workspace / "results", task) is None:
            local_record.write_text_whole(workspace / "results" / f"{task}.txt", entry["reply"] + "\n")
        _mark(workspace, task, "answered", seat)
    if not entry.get("lifted"):
        hold = read_hold(workspace, seat)
        # A relaunch keeps the hold: a switch's restart stays held, and a retry's child lifts it
        # itself, so a restart that never happens leaves the pause in force.
        keep = "relaunch" in entry
        if entry.get("ok") and not keep and hold and hold.get("status") == "held":
            clear(workspace, now, by=task, seat=seat)
        _mark(workspace, task, "lifted", seat)
    if not entry.get("archived"):
        live = workspace / "tasks" / f"{task}.txt"
        if live.exists():
            _archive_task(workspace, live)
        _mark(workspace, task, "archived", seat)
    if "relaunch" in entry and "relaunched" not in entry:
        model = entry["relaunch"].get("model")
        if not relaunch:
            # The launcher's gate: the core is starting anyway, so a retry only lifts the hold.
            if entry.get("ok") and not model:
                clear(workspace, now, by=task, seat=seat)
            _mark(workspace, task, "relaunched", seat)
        elif entry.get("dispatched_at") is None:
            # The intent is recorded before the child exists; only the child records the outcome.
            _mark(workspace, task, "dispatched_at", seat, value=now)
            if not _spawn_relaunch(workspace, relaunch, model, task, seat):
                _relaunch_not_started(workspace, task, seat)
        elif not entry.get("launch_started") and now - float(entry["dispatched_at"]) > DISPATCH_GRACE_S:
            _relaunch_not_started(workspace, task, seat)


def _relaunch_not_started(workspace: Path, task: str, seat: Optional[str]) -> None:
    _mark(workspace, task, "relaunched", seat, value=False)
    _tell_owner(workspace, 'I could not start the restart, so it is still paused. Send "retry now" to try again.')


def _spawn_relaunch(workspace: Path, relaunch: dict, model: Optional[str], task: Optional[str] = None,
                    seat: Optional[str] = None) -> bool:
    """Start `relaunch` detached, so it outlives the monitor whose core it restarts."""
    import subprocess
    cmd = [sys.executable, str(Path(__file__).resolve()), "relaunch", "--workspace", str(workspace)]
    if task:
        cmd += ["--task", task] + (["--seat", seat] if seat else [])
    if relaunch.get("command"):
        cmd += ["--", *relaunch["command"]]
    else:
        cmd += ["--launcher", relaunch["launcher"]]
        if model:
            cmd += ["--model", model, "--switch-entry", relaunch["switch"]]
    # The monitor inherits the launcher's in-session marker, but it runs outside the core session.
    env = {k: v for k, v in os.environ.items() if k != "SUTANDO_CORE_SESSION"}
    try:
        subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def relaunch_core(workspace: Path, launcher: Optional[str], model: Optional[str] = None,
                  switch_entry: Optional[str] = None, run=None, command: Optional[list] = None,
                  task: Optional[str] = None, seat: Optional[str] = None) -> bool:
    """Restart a live core from outside it; with `model`, the restart is held by the hold still in
    force and the switch then writes the model and starts the core. A worker seat's restart is the
    `command` its pool injected. For a recorded action (`task`), a retry lifts the hold just before
    its restart and puts it back when the restart fails, and the outcome is recorded on the action.
    The owner hears of a failure."""
    import subprocess
    run = run or subprocess.run
    workspace = Path(workspace)
    lifted = False
    if task:
        _mark(workspace, task, "launch_started", seat, value=time.time())
        hold = read_hold(workspace, seat)
        if not model and hold and hold.get("status") == "held":
            clear(workspace, by=task, seat=seat)
            lifted = True
    ok = _relaunch(workspace, launcher, model, switch_entry, run, command)
    if task:
        if not ok and lifted:
            reinstate(workspace, by=task, seat=seat)
        _mark(workspace, task, "relaunched", seat, value=ok)
    return ok


def _relaunch(workspace: Path, launcher: Optional[str], model: Optional[str], switch_entry: Optional[str],
              run, command: Optional[list]) -> bool:
    import subprocess

    def rc(cmd):
        try:
            return run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       timeout=RELAUNCH_TIMEOUT_S).returncode
        except (OSError, subprocess.SubprocessError):
            return None
    if command:
        ok = rc(list(command)) == 0
        if not ok:
            _tell_owner(workspace, 'I could not restart the worker, so it is still paused. Send "retry now" to try again.')
        return ok
    first = rc([bash_exe(), launcher, "--restart"])
    ok = first == 0 if not model else first in (0, HOLD_EXIT)
    if ok and model:
        ok = bool(switch_entry) and rc([bash_exe(), switch_entry, model]) == 0
    if not ok:
        _tell_owner(workspace, f"I could not restart the core{' on ' + model if model else ''}, so it is "
                    "still paused. Pick a model in the core-model card under Agent Settings, Runtime, "
                    'Model, or send "retry now" to try again.')
    return ok


def _tell_owner(workspace: Path, text: str, name: str = "core-limit-relaunch") -> None:
    from local_record import write_text_whole
    from proactive_routing import proactive_filename
    try:
        write_text_whole(Path(workspace) / "results" / proactive_filename(f"{name}-{int(time.time() * 1000)}"),
                         "[dm-only]\n" + text + "\n")
    except OSError:
        pass


def handle_owner_actions(workspace: Path, now: Optional[float] = None, *,
                         switch_cmd: Optional[str] = None, relaunch: Optional[dict] = None,
                         seat: Optional[str] = None) -> list:
    """Act on the owner's "switch to <model>" / "retry now" replies while a hold is in force.
    Each reply is answered in its own conversation and acted on once; returns their ids.
    `relaunch` ({"launcher", "switch"}, or a worker seat's {"command"}) is given for a live seat:
    each action restarts it, and a reply older than REPLY_TTL_S is refused. Every action and
    refusal is audited."""
    import subprocess
    now = time.time() if now is None else now
    workspace = Path(workspace)
    for entry in _recorded_actions(read_hold(workspace, seat)):
        if not _done(entry):
            _finish(workspace, entry, now, relaunch, seat)
    done = []
    for path in sorted((workspace / "tasks").glob("task-*.txt")):
        hold = active_hold(workspace, now, seat)
        if not hold:
            break
        # A message that predates this hold was about an earlier one; it waits for the core.
        if path.stem in set(hold.get("present_at_hold") or []) or _task_predates(path, hold.get("started_at")):
            continue
        sole = [s_ for s_, _h in _active_holds(workspace, now)] == [seat]
        action = _owner_action(path, workspace, hold, sole)
        if action is None:
            why = _refusal(path, workspace, hold, sole)
            if why and path.stem not in (hold.get("refused") or []):
                _audit(workspace, path, seat, None, f"refused: {why}", now)
                _amend_hold(workspace, seat, lambda h, t=path.stem: dict(
                    h, refused=((h.get("refused") or []) + [t])[-HELD_TASKS_MAX:]))
                if why == "ambiguous" and _find_result_for(workspace, path.stem) is None:
                    _answer_and_archive(workspace, path, "Several of my seats are paused, so I did not act on that. "
                                        "Reply to the pause message of the one you mean.")
            continue
        if (path.stem in {a["task"] for a in _recorded_actions(hold)} or path.stem in _acted(workspace)
                or _find_result_for(workspace, path.stem)):
            _audit(workspace, path, seat, action, "refused: replay", now)
            _archive_task(workspace, path)
            continue
        # Every path (the live monitor and the launcher's startup sweep) goes through the one gate:
        # fresh, and claimed durably before anything runs.
        import recovery_gate
        key = f"reply:{seat or 'core'}:{path.stem}"
        admitted = recovery_gate.admit(workspace, key, _task_time(path), now, REPLY_TTL_S)
        if not admitted.ok:
            _audit(workspace, path, seat, action, f"refused: {admitted.why}", now)
            _answer_and_archive(workspace, path, _GATE_REFUSALS.get(admitted.why, _GATE_REFUSALS["replay"]))
            continue
        kind, model = action
        who = (hold.get("seat_label") or seat) if seat else None
        if relaunch and seat:
            ok = kind == "retry" and bool(relaunch.get("command"))
            reply = (f"Retrying now: I am restarting {who}. If the limit is still in force it pauses again and I will tell you."
                     if ok else f'{_seat_model_switch()} Send "retry now" to restart {who}.')
        elif relaunch:
            ok = kind == "retry" or bool(relaunch.get("switch"))
            reply = ("Retrying now: I am restarting the core. If the limit is still in force it pauses again and I will tell you."
                     if kind == "retry" else
                     f"Switching the core to {model}: I am restarting it on {model} now, and it answers your waiting "
                     "messages once it is up. If that fails I will tell you here."
                     if ok else "I could not switch the model from here; use the core-model card under Agent Settings.")
        elif kind == "retry":
            ok, reply = True, "Retrying now: the core is starting. If the limit is still in force it pauses again and I will tell you."
        elif not switch_cmd:
            ok, reply = False, "I could not switch the model from here; use the core-model card under Agent Settings."
        else:
            # Admitted above: a crash from here on reports this reply interrupted, never runs it again.
            run = subprocess.run([bash_exe(), switch_cmd, model, "--offline"], capture_output=True, text=True, timeout=60)
            ok = run.returncode == 0
            reply = (f"Switched the core to {model}. It is starting now and will answer your waiting messages."
                     if ok else f"I could not switch the core to {model}; it stays paused. Try the core-model card under Agent Settings.")
        entry = {"task": path.stem, "kind": kind, "model": model, "ok": ok, "reply": reply, "at": now}
        if relaunch and ok:
            entry["relaunch"] = {"model": model}
        _amend_hold(workspace, seat, lambda h, e=entry: dict(h, actions=_recorded_actions(h) + [e]))
        _record_acted(workspace, path.stem)
        _audit(workspace, path, seat, action, "done" if ok else "refused: unsupported", now)
        _finish(workspace, entry, now, relaunch, seat)
        recovery_gate.finish(workspace, key, "done" if ok else "refused", now)
        done.append(path.stem)
    return done


_GATE_REFUSALS = {
    "stale": "That reply is more than 10 minutes old, so I did not act on it. Send it again if you still want it.",
    "interrupted": "I was interrupted while acting on that reply, so I did not do it again. Check the core's state, "
                   "then send it again if you still want it.",
    "replay": "I already acted on that reply.",
}


def _find_result_for(workspace: Path, task: str):
    from local_task_protocol import find_result
    return find_result(Path(workspace) / "results", task)


def _answer_and_archive(workspace: Path, path: Path, text: str) -> None:
    import local_record
    if _find_result_for(workspace, path.stem) is None:
        local_record.write_text_whole(Path(workspace) / "results" / f"{path.stem}.txt", text + "\n")
    if path.exists():
        _archive_task(workspace, path)


def _archive_task(workspace: Path, path: Path) -> None:
    """Take an answered reply out of the live queue so a returning core never acts on it again.
    The shared never-delete archive keeps it findable for the bridge that delivers the answer."""
    from task_archive import archive_file
    archive_file(path, "tasks", path.stem, tasks_dir=workspace / "tasks" / "archive",
                 results_dir=workspace / "results" / "archive", log=lambda m: None)


def _projects_dir(cwd: Optional[str]) -> Optional[Path]:
    if not cwd:
        return None
    from util_paths import claude_home_path, claude_project_slug
    return claude_home_path("projects", claude_project_slug(cwd))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    gate = sub.add_parser("gate", help="decide whether the core may launch now")
    gate.add_argument("--cwd", default="", help="the core's working directory (finds its transcripts)")
    gate.add_argument("--switch-entry", default="", help="the model-switch entry the launcher provides")
    gate.add_argument("--card-entry", default="", help="the desktop's local-card presenter, when the launcher has one")
    sub.add_parser("status", help="print the hold record")
    held = sub.add_parser("held", help="exit 0 and print the reason while a hold is in force")
    held.add_argument("--workspace", default="", help="the workspace to read (default: the resolved one)")
    left = sub.add_parser("left-continue", help="exit 0 while an account-switch continue may stand unsent in a seat's input box")
    left.add_argument("--workspace", required=True)
    left.add_argument("--seat", default="", help="a worker's tmux session (default: the core)")
    left.add_argument("--removed", action="store_true", help="record that it was taken out")
    who = sub.add_parser("signed-in", help="print the fingerprint of the account a session's folder is signed in to, or none")
    who.add_argument("--workspace", required=True)
    who.add_argument("--seat", default="", help="a worker's tmux session (default: the core)")
    same = sub.add_parser("on-launch-account", help="exit 0 only while a session's folder is signed in to the account it was launched with")
    same.add_argument("--session", required=True, help="the tmux session")
    same.add_argument("--workspace", default="", help="the workspace to read (default: the resolved one)")
    sub.add_parser("clear", help="lift the hold now")
    rel = sub.add_parser("relaunch", help="restart a live core from outside it (the monitor's action)")
    rel.add_argument("--workspace", required=True)
    rel.add_argument("--launcher", default="", help="the core launcher (start-cli.sh)")
    rel.add_argument("--model", default="", help="restart on this model")
    rel.add_argument("--switch-entry", default="", help="the model-switch entry")
    rel.add_argument("--task", default="", help="the recorded action this restart carries out")
    rel.add_argument("--seat", default="", help="the worker seat whose hold that action is on")
    rel.add_argument("command", nargs=argparse.REMAINDER, help="after --: a worker seat's injected restart")
    args = ap.parse_args(argv)
    if args.cmd == "relaunch":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command and not args.launcher:
            ap.error("relaunch needs --launcher or a command after --")
        return 0 if relaunch_core(Path(args.workspace), args.launcher or None, args.model or None,
                                  args.switch_entry or None, command=command, task=args.task or None,
                                  seat=args.seat or None) else 1
    if args.cmd == "left-continue":
        return 0 if left_continue(Path(args.workspace), args.seat or None, args.removed) else 1
    if args.cmd == "signed-in":
        print(signed_in(Path(args.workspace), args.seat or None))
        return 0
    if args.cmd == "on-launch-account":
        signed_in_as = on_launch_account(Path(args.workspace) if args.workspace else resolve_workspace(), args.session)
        if signed_in_as:
            print(signed_in_as)
        return 0 if signed_in_as else 1
    if args.cmd == "held":
        hold = active_hold(Path(args.workspace) if args.workspace else resolve_workspace())
        if hold:
            print(hold.get("reason") or status_line(hold))
        return 0 if hold else 1
    workspace = resolve_workspace()
    if args.cmd == "status":
        hold = read_hold(workspace)
        print(json.dumps(hold or {}, indent=2))
        return 0
    if args.cmd == "clear":
        hold = clear(workspace)
        print("hold lifted" if hold and hold.get("status") == "cleared" else "no hold in force")
        return 0
    handle_owner_actions(workspace, switch_cmd=args.switch_entry or None)
    model, account = launch_identity(workspace)
    decision = decide(workspace, projects_dir=_projects_dir(args.cwd), launch_model=model,
                      launch_account=account, card_entry=args.card_entry or None)
    if decision.launch:
        record_launch_account(workspace, account)
        return 0
    print(decision.line)
    return HOLD_EXIT


if __name__ == "__main__":
    sys.exit(main())
