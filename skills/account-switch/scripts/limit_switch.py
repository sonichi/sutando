#!/usr/bin/env python3
"""On a usage limit, move the core's sign-in folder to the next saved account, once, and tell the owner.

A self-run Claude core and the pool workers on its folder share one sign-in, so one account's limit
stops them all. With ACCOUNT_SWITCH_AUTO_ON_LIMIT on (the skill's manifest `config`; on by default), the
session monitor that sees the limit runs the account card's `auto-switch`, which calls `run` here:

- The switch is the account card's own (`claude_signins.switch`), and the workers follow by the pool's
  own move, as after a tap. Nothing is probed beforehand: a saved sign-in the token service refuses is
  found by the switch itself, skipped, and named in the owner's one line.
- Order: ACCOUNT_SWITCH_AUTO_ORDER (comma-separated starts of account labels) first; then the account
  whose usage window resets soonest, so quota about to expire is spent first: its weekly reset as the
  quota record last kept it for that login (src/quota_record.py, read through quota_status), else its
  5-hour one, and only a reset still ahead. An account with no such reset comes after those with one;
  ties go to the most recently used. Never the account in use, one marked as needing a new sign-in,
  one whose own limit is remembered as still standing, or one the quota record shows refused or used
  up until a reset still ahead.
- One owner of the action: every monitor (the core's and each worker's) asks here, under one lock, and
  the ledger `<workspace>/state/account-limit-switch.json` holds which accounts hit a limit and until
  when, and the last automatic switch. A limit shown by a session that is not yet on the folder's
  account is the account already left: nothing more is done for it.
- At most one automatic switch per ACCOUNT_SWITCH_AUTO_MIN_GAP_MIN minutes. Nothing here runs on a
  timer, so an account whose limit reset is never switched back to by itself.
- None while a switch from the card is under way or the core's continue from an earlier switch is open.

`run` returns {"status": ...}: `switched` (the owner was told in one line; no card), `already` (the
folder left that account; no card), `busy` (ask again shortly), and `off`, `unsupported`, `unread`,
`recent`, `none`, `unattributed` (the session's folder changed its sign-in under it and it has not
been launched again, so the limit may be the account left's: nothing is marked limited and no account
is moved away from),
`moved` (the sign-in in use changed under the switch: no other account is
tried), `unconfirmed` (a switch failed without confirming it changed nothing: no other
account is tried), `all-limited` (the caller's own limit card follows, led by `note` when given).
Account names appear only in the owner's line and in `note`, which leads the owner's card.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Callable, Optional

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _p in (str(_REPO / "src"), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import claude_signins as signins  # noqa: E402

MANIFEST = _HERE.parent / "manifest.json"
SETTING = "ACCOUNT_SWITCH_AUTO_ON_LIMIT"
GAP = "ACCOUNT_SWITCH_AUTO_MIN_GAP_MIN"
ORDER = "ACCOUNT_SWITCH_AUTO_ORDER"
DEFAULT_GAP_MIN = 10.0
LEDGER = ("state", "account-limit-switch.json")
LOCK = ("state", "account-limit-switch.lock")
# A limit that named no reset time is remembered this long.
UNKNOWN_RESET_S = 3600.0
OFF_WORDS = ("0", "false", "no", "off")

OFF, UNSUPPORTED, UNREAD, BUSY, ALREADY = "off", "unsupported", "unread", "busy", "already"
RECENT, NONE, ALL_LIMITED, SWITCHED = "recent", "none", "all-limited", "switched"
UNCONFIRMED, MOVED, UNATTRIBUTED = "unconfirmed", "moved", "unattributed"
SWITCH_BUSY = "busy"


def settings(environ=None) -> dict:
    """{on, gap_s, order} as the skill reads its config (CLI > env > host .env > manifest); on unless
    a value says off, the default gap for one that is no number."""
    import skill_config

    def value(key: str) -> str:
        try:
            return skill_config.config_value(key, MANIFEST, environ=environ)
        except Exception:  # noqa: BLE001 - an unreadable value is an unset one
            return ""
    try:
        gap = float(value(GAP))
    except ValueError:
        gap = DEFAULT_GAP_MIN
    return {"on": value(SETTING).lower() not in OFF_WORDS,
            "gap_s": (gap if gap >= 0 else DEFAULT_GAP_MIN) * 60.0,
            "order": [w.strip().lower() for w in value(ORDER).split(",") if w.strip()]}


def _ledger(ws: Path) -> dict:
    try:
        data = json.loads(ws.joinpath(*LEDGER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    limited = data.get("limited") if isinstance(data.get("limited"), dict) else {}
    last = data.get("last") if isinstance(data.get("last"), dict) else {}
    return {"limited": {k: float(v) for k, v in limited.items() if isinstance(v, (int, float))},
            "last": last if isinstance(last.get("at"), (int, float)) else {}}


def _keep(ws: Path, led: dict, now: float) -> None:
    from local_record import write_whole
    write_whole(ws.joinpath(*LEDGER), {"v": 1, "limited": {k: v for k, v in led["limited"].items() if v > now},
                                       "last": led["last"]})


def _locked(ws: Path):
    from file_lock import locked_file
    return locked_file(ws.joinpath(*LOCK), create_mode=0o600)


def limited(ws: Path, now: Optional[float] = None) -> dict:
    """{key: until} of the accounts whose usage limit is remembered as still standing."""
    now = time.time() if now is None else now
    return {k: v for k, v in _ledger(ws)["limited"].items() if v > now}


# The window whose reset orders the accounts, first known wins: the weekly one stays put while an
# account is not in use, the 5-hour one has usually passed and starts again on its first request.
RESET_WINDOWS = ("seven_day", "five_hour")


REPORT_CLEARS_WEEK_PCT = 95.0  # a report clears a stored used-up week only at or below this


def quota_resets(ws: Path, keys: list, now: float) -> tuple:
    """({key: its next reset}, {key: refused or used up until}) for the saved sign-ins `keys`, from the
    entry the quota record keeps for each login (the key is that login's digest). Unread is ({}, {})."""
    try:
        import quota_record
        import quota_status
        from workspace_default import status_read_path
        payload = quota_record.read(status_read_path(quota_record.QUOTA_FILE, ws))
        seats = {k: quota_status.record_for_seat(payload, k) for k in keys}
        blocks = {k: quota_status.project(r, now) for k, r in seats.items()}
        stored = {k: quota_status.project({a: b for a, b in r.items() if a != "usage_report"}, now)
                  for k, r in seats.items() if isinstance(r, dict)}
    except Exception:  # noqa: BLE001 - no reading: the order without it
        return {}, {}
    soonest, full = {}, {}
    for key, block in blocks.items():
        wins = [block[w] for w in RESET_WINDOWS if isinstance((block or {}).get(w), dict)]
        ahead = [w for w in wins if isinstance(w.get("resets_at"), int) and w["resets_at"] > now]
        if ahead:
            soonest[key] = float(ahead[0]["resets_at"])
        until = [float(w["resets_at"]) for w in ahead if (w.get("used_pct") or 0) >= 100]
        resumes = block.get("resumes_at") if block and block.get("limit_state") == "rejected" else None
        until += [float(resumes)] if isinstance(resumes, int) and resumes > now else []
        old = ((stored.get(key) or {}).get("seven_day")) or {}
        shown = (block or {}).get("seven_day") or {}
        held = (stored.get(key) or {}).get("resumes_at") if (stored.get(key) or {}).get("limit_state") == "rejected" \
            else None
        for end in (old.get("resets_at") if (old.get("used_pct") or 0) >= 100 else None, held):
            if isinstance(end, int) and end > now and (shown.get("used_pct") or 0) > REPORT_CLEARS_WEEK_PCT:
                until.append(float(end))
        used_up = quota_status.report_window(seats[key], "session", now) if isinstance(seats.get(key), dict) else None
        if used_up and used_up["used_pct"] >= 100 and isinstance(used_up.get("resets_at"), int):
            until.append(float(used_up["resets_at"]))  # a fresh report's used-up 5-hour row holds it
        if until:
            full[key] = max(until)
    return soonest, full


def ordered(rows: list, used: dict, order: list, resets: Optional[dict] = None) -> list:
    """`rows` in the order they are tried: the owner's order first, then the soonest reset among those
    with one known (`resets`), then the most recently used."""
    resets = resets or {}

    def rank(row):
        label = row["label"].lower()
        named = next((i for i, start in enumerate(order) if label.startswith(start)), len(order))
        return named, row["key"] not in resets, resets.get(row["key"], 0.0), -int(used.get(row["key"]) or 0), label
    return sorted(rows, key=rank)


def candidates(rows: list, held: dict, used: dict, order: list, resets: Optional[dict] = None) -> list:
    """The saved sign-ins a switch may try: not in use, not needing a new sign-in, not at a limit."""
    return ordered([r for r in rows if not r["current"] and not r["dead"] and r["key"] not in held], used, order,
                   resets)


def _when(at: float, now: float) -> str:
    import core_quota_notice
    return core_quota_notice.reset_from_epoch(at, now)


def owner_line(left: str, reset: str, to: str, refused: list) -> str:
    said = f"{left} hit its usage limit{f' (resets {reset})' if reset else ''}, so I switched to {to}."
    for label in refused:
        said += f" {label}'s saved sign-in no longer works; sign in again to use it."
    return said


def all_limited_note(rows: list, held: dict, now: float) -> str:
    """The card's extra words once every other saved account is at its own limit: the earliest reset."""
    waiting = [(held[r["key"]], r["label"]) for r in rows if not r["current"] and not r["dead"] and r["key"] in held]
    if not waiting:
        return ""
    until, label = min(waiting)
    return f"The other saved accounts are at their usage limit too; the earliest, {label}, resets {_when(until, now)}."


def tell_owner(ws: Path, line: str, now: float) -> bool:
    """One line to the owner's DM, through the outbox."""
    try:
        import result_publish
        from proactive_routing import proactive_filename
        result_publish.publish_text(ws / "results" / proactive_filename(f"account-auto-switch-{int(now * 1000)}"),
                                    "[dm-only]\n" + line + "\n")
        return True
    except Exception:  # noqa: BLE001 - the switch stands; only the line is lost
        return False


def _shares(ws: Path, cdir: Path, seat: str, clh) -> bool:
    folder = clh.launch_folder(ws, seat)
    return bool(folder) and os.path.realpath(folder) == os.path.realpath(str(cdir))


def run(ws: Path, cdir: Optional[Path], *, seat: Optional[str] = None, reset_at: Optional[float] = None,
        reset: str = "", now: Optional[float] = None, environ=None, refusal: Callable[[], str] = lambda: "",
        switch: Optional[Callable] = None, moves: Callable[[], object] = lambda: None,
        tell: Optional[Callable] = None, clh=None) -> dict:
    """One session's usage limit, reported by its monitor (`seat`: a worker's tmux session, None the
    core). `refusal()` is why the card's own tap would not switch this core in place now ('' when it
    would, SWITCH_BUSY while one is under way); `switch`, `moves` and `tell` are the card's own."""
    now = time.time() if now is None else now
    cfg = settings(environ)
    if not cfg["on"]:
        return {"status": OFF}
    if clh is None:
        import core_limit_hold as clh
    why = "unknown-folder" if cdir is None else refusal()
    if why:
        return {"status": BUSY if why == SWITCH_BUSY else UNSUPPORTED, "why": why}
    if seat and not _shares(ws, cdir, seat, clh):
        return {"status": UNSUPPORTED, "why": "own-folder"}
    switch = switch or (lambda w, c, k, e="": signins.switch(w, c, k, e, by=signins.signin_moves.AUTO))
    tell = tell or tell_owner
    with _locked(ws):
        current, on = signins.current_key(cdir), clh.limit_account(ws, seat)
        if not current or not on:
            return {"status": UNREAD}
        if clh.account_continue_open(ws, now):
            return {"status": BUSY, "why": "continue-open"}
        if on != current:
            return {"status": ALREADY, "from": on, "to": current}
        if not clh.limit_attributable(ws, seat):
            # Its folder's sign-in changed under it: until it is launched again, whose limit this is, is not known.
            return {"status": UNATTRIBUTED}
        led = _ledger(ws)
        led["limited"][current] = float(reset_at) if reset_at and float(reset_at) > now else now + UNKNOWN_RESET_S
        held = {k: v for k, v in led["limited"].items() if v > now}
        last = led["last"]
        if last and 0 <= now - float(last["at"]) < cfg["gap_s"]:
            _keep(ws, led, now)
            return {"status": RECENT, "at": last["at"]}
        rows = signins.saved(ws, cdir, current)
        resets, full = quota_resets(ws, [r["key"] for r in rows if not r["current"]], now)
        # Not kept on the ledger: the quota record is its own memory of those.
        held = {**full, **held}
        tries = candidates(rows, held, signins.used_at(ws), cfg["order"], resets)
        if not tries:
            _keep(ws, led, now)
            note = all_limited_note(rows, held, now)
            return {"status": ALL_LIMITED, "note": note} if note else {"status": NONE}
        left = signins.label_for(ws, current, signins.oauth_account(str(cdir)) or {})
        # Kept before the switch: one cut off part-way is not made again inside the gap.
        led["last"] = {"at": now, "from": current, "to": "", "by": seat or "core"}
        _keep(ws, led, now)
        refused, to, words = [], None, ""
        for row in tries:
            if signins.current_key(cdir) != current:
                break
            ok, words = switch(ws, cdir, row["key"], current)
            if ok is True:
                to = row
                break
            if signins.said_moved(words) or signins.current_key(cdir) != current:
                break
            if not signins.left_unchanged(ok, str(words)):
                # The folder may be part-way: the ledger keeps the try, and the card shows what is there.
                return {"status": UNCONFIRMED, "refused": len(refused)}
            if any(r["key"] == row["key"] and r["dead"] for r in signins.saved(ws, cdir, current)):
                refused.append(row["label"])
        if to is None:
            # Nothing changed here: a later limit may try again.
            led["last"] = last
            _keep(ws, led, now)
            gone = signins.current_key(cdir) != current or signins.said_moved(words)
            return {"status": MOVED if gone else NONE, "refused": len(refused)}
        led["last"]["to"] = to["key"]
        _keep(ws, led, now)
        moves()
        said = reset or (_when(float(reset_at), now) if reset_at else "")
        told = tell(ws, owner_line(left, said, to["label"], refused), now)
        return {"status": SWITCHED, "from": current, "to": to["key"], "refused": len(refused), "told": bool(told)}
