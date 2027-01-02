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
`recent`, `none`, `unattributed` (the session's folder changed its sign-in under it and the failure
in its transcript is tied to no turn begun after that settled, so the limit may be the account left's:
nothing is marked limited and no account is moved away from),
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
from quota_status import HOLD_CAP_S as UNNAMED_HOLD_S, HOLD_CEILING_PCT as REPORT_CLEARS_WEEK_PCT  # noqa: E402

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
    held = data.get("held") if isinstance(data.get("held"), dict) else {}
    return {"limited": {k: float(v) for k, v in limited.items() if isinstance(v, (int, float))},
            "last": last if isinstance(last.get("at"), (int, float)) else {},
            "held": {k: v for k, v in held.items() if isinstance(v, dict) and isinstance(v.get("L"), (int, float))}}


def _keep(ws: Path, led: dict, now: float) -> None:
    """The ledger written whole, only the entries still standing. `limited` is the plain end beside each limit, for
    an older reader: this code never reads it for an entry that has its limit time and figures in `held`."""
    from local_record import write_whole
    live = set(_standing(ws, led, now)[0]) if now else set()
    write_whole(ws.joinpath(*LEDGER), {"v": 2, "limited": {k: v for k, v in led["limited"].items() if k in live},
                                       "last": led["last"], "held": {k: v for k, v in led.get("held", {}).items() if k in live}})


def _locked(ws: Path):
    from file_lock import locked_file
    return locked_file(ws.joinpath(*LOCK), create_mode=0o600)


def limited(ws: Path, now: Optional[float] = None) -> dict:
    """{key: until} of the accounts whose usage limit is remembered as still standing."""
    now = time.time() if now is None else now
    return _standing(ws, _ledger(ws), now)[0]


def _seat_record(ws: Path, key: str):
    """The quota record's entry for login `key`; None when it cannot be read."""
    try:
        import quota_record
        import quota_status
        from workspace_default import status_read_path
        return quota_status.record_for_seat(quota_record.read(status_read_path(quota_record.QUOTA_FILE, ws)), key)
    except Exception:  # noqa: BLE001 - unread: no figures, the floor from the limit time
        return None


def _standing(ws: Path, led: dict, now: float) -> tuple:
    """({key: until}, {keys whose end is a guess}) as the ledger reads now: each entry's end is worked out from its
    limit time, the figures kept with it and the record as it is now (quota_status.hold_end); a named reset is its
    own end; an entry from an older writer, with no limit time, keeps its plain end."""
    out, guessed = {}, set()
    for k, plain in led["limited"].items():
        meta = led.get("held", {}).get(k)
        if meta is None:
            end, guess = plain, False
        elif isinstance(meta.get("named"), (int, float)):
            end, guess = float(meta["named"]), False
        else:
            import quota_status
            end, guess = quota_status.hold_end(float(meta["L"]), meta, _seat_record(ws, k), now,
                                               REPORT_CLEARS_WEEK_PCT, UNNAMED_HOLD_S)
        if end > now:
            out[k] = end
            if guess:
                guessed.add(k)
    return out, guessed


def release(ws: Path, key: str) -> None:
    """The owner switched to `key` by hand and it worked: its hold is dropped; a later limit starts a new one."""
    with _locked(ws):
        led = _ledger(ws)
        led["limited"].pop(key, None)
        led["held"].pop(key, None)
        _keep(ws, led, time.time())


# The window whose reset orders the accounts, first known wins: the weekly one stays put while an
# account is not in use, the 5-hour one has usually passed and starts again on its first request.
RESET_WINDOWS = ("seven_day", "five_hour")




def _project_or_none(rec, now: float):
    """quota_status.project of one account's record; None for a record it cannot read, so that one damaged record
    leaves every other account's answer as it is."""
    import quota_status
    try:
        return quota_status.project(rec, now)
    except Exception:  # noqa: BLE001 - one damaged record
        return None


def quota_resets(ws: Path, keys: list, now: float, guessed=None) -> tuple:
    """({key: its next reset}, {key: refused or used up until}) for the saved sign-ins `keys`, from the
    entry the quota record keeps for each login (the key is that login's digest). A refusal the record holds,
    with its time, ends where quota_status.hold_end says. Unread is ({}, {})."""
    try:
        import quota_record
        import quota_status
        from workspace_default import status_read_path
        payload = quota_record.read(status_read_path(quota_record.QUOTA_FILE, ws))
        seats = {k: quota_status.record_for_seat(payload, k) for k in keys}
        blocks = {k: _project_or_none(r, now) for k, r in seats.items()}
    except Exception:  # noqa: BLE001 - no reading: the order without it
        return {}, {}
    soonest, full = {}, {}
    for key, block in blocks.items():
        try:
            reset, end, guess_end = _one_account(quota_status, block, seats.get(key), now)
        except Exception:  # noqa: BLE001 - one damaged record leaves that account at its floor, or out, and every other as it is
            reset, end, guess_end = None, _floor_of(quota_status, seats.get(key), now), None
            guess_end = end
        if reset is not None:
            soonest[key] = reset
        if end is not None and end > now:
            full[key] = end
            if guessed is not None and guess_end is not None and end == guess_end:
                guessed.add(key)
    return soonest, full


def _floor_of(quota_status, rec, now: float):
    """The floor from a damaged record's own refusal time, when that is readable; else None."""
    try:
        at = quota_status.refused_at(rec) if isinstance(rec, dict) and rec.get("limit_state") == "rejected" else None
        return at + UNNAMED_HOLD_S if at is not None else None
    except Exception:  # noqa: BLE001 - not even that: the account is left out
        return None


def _one_account(quota_status, block, rec, now: float) -> tuple:
    """(its next reset, until when it is refused or used up, the end when that end is a guess) for one record."""
    wins = [block[w] for w in RESET_WINDOWS if isinstance((block or {}).get(w), dict)]
    ahead = [w for w in wins if isinstance(w.get("resets_at"), int) and w["resets_at"] > now]
    reset = float(ahead[0]["resets_at"]) if ahead else None
    report_only = isinstance(rec, dict) and not quota_status._window(rec, "5h")   # a window only a report names: below
    at = quota_status.refused_at(rec) if isinstance(rec, dict) and rec.get("limit_state") == "rejected" else None
    # A refusal with its time is decided by hold_end alone; a stored window at 100% counts for an account never refused.
    until = [] if at is not None else [float(w["resets_at"]) for w in ahead if (w.get("used_pct") or 0) >= 100
                                       and not (report_only and w is (block or {}).get("five_hour"))]
    guess_end = None
    if at is not None:
        end, guess = quota_status.hold_end(at, quota_status.figures_at(rec, at), rec, now,
                                           REPORT_CLEARS_WEEK_PCT, UNNAMED_HOLD_S)
        until.append(end)
        guess_end = end if guess else None
    else:
        resumes = block.get("resumes_at") if block and block.get("limit_state") == "rejected" else None
        until += [float(resumes)] if isinstance(resumes, int) and resumes > now else []
    used_up = quota_status.report_window(rec, "session", now) if isinstance(rec, dict) else None
    if used_up and used_up["used_pct"] >= 100 and isinstance(used_up.get("resets_at"), int):
        read = quota_status._own_report(rec, now)[1]       # a fresh report's used-up 5-hour row holds it,
        until.append(min(float(used_up["resets_at"]), read + UNNAMED_HOLD_S))  # five hours from its reading at most
    until = [u for u in until if u > now]
    return reset, (max(until) if until else None), guess_end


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


MAY_NOT_WORK = "{label}'s saved sign-in may no longer work; sign in again if switching to it fails."


def owner_line(left: str, reset: str, to: str, refused: list, stays: str = "", unsure: str = "") -> str:
    """`unsure`: the accounts whose renewed sign-in was lost on the way (MAY_NOT_WORK). `stays`: what may keep the core from going back: a sign-in left unsaved, workers still on that account."""
    said = f"{left} hit its usage limit{f' (resets {reset})' if reset else ''}, so I switched to {to}."
    for label in refused:
        said += f" {label}'s saved sign-in no longer works; sign in again to use it."
    said += f" {unsure}" if unsure else ""
    return f"{said} {stays}" if stays else said


def all_limited_note(rows: list, held: dict, now: float, guessed=()) -> str:
    """The card's extra words once every other saved account is at its own limit: the earliest reset, or
    when it will be tried again if that time is a guess."""
    waiting = [(held[r["key"]], r["label"], r["key"]) for r in rows
               if not r["current"] and not r["dead"] and r["key"] in held]
    if not waiting:
        return ""
    until, label, k = min(waiting)
    if k in guessed:
        return f"The other saved accounts are at their usage limit too; I'll try {label} again at about {_when(until, now)}."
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
            # Its folder's sign-in changed and the failure is tied to no turn begun since: not known whose it is.
            return {"status": UNATTRIBUTED}
        led = _ledger(ws)
        standing = _standing(ws, led, now)[0].get(current)
        if reset_at and float(reset_at) > now:     # named, and ahead: it is the end, even when earlier
            led["limited"][current], led["held"][current] = float(reset_at), {"L": now, "named": float(reset_at)}
        elif standing is None:                      # no hold stands: this limit starts one; a repeat of it moves nothing
            import quota_status
            try:
                figs = quota_status.figures_at(_seat_record(ws, current), now)
            except Exception:  # noqa: BLE001 - a damaged record of the account in use: the floor from the limit time
                figs = {"five": None, "week": None, "fresh": None}
            entry = {"L": now, **figs}
            led["limited"][current] = quota_status.hold_end(now, entry, _seat_record(ws, current), now,
                                                            REPORT_CLEARS_WEEK_PCT, UNNAMED_HOLD_S)[0]
            led["held"][current] = entry
        held, guessed = _standing(ws, led, now)
        last = led["last"]
        if last and 0 <= now - float(last["at"]) < cfg["gap_s"]:
            _keep(ws, led, now)
            return {"status": RECENT, "at": last["at"]}
        rows = signins.saved(ws, cdir, current)
        record_guessed = set()
        resets, full = quota_resets(ws, [r["key"] for r in rows if not r["current"]], now, record_guessed)
        # Not kept on the ledger: the quota record is its own memory of those.
        held = {k: max(held.get(k, 0.0), full.get(k, 0.0)) for k in {*held, *full}}
        listed = _standing(ws, led, now)[0]
        guessed = {k for k in guessed if held.get(k) == listed.get(k)} | {k for k in record_guessed if held.get(k) == full.get(k)}
        tries = candidates(rows, held, signins.used_at(ws), cfg["order"], resets)
        if not tries:
            _keep(ws, led, now)
            note = all_limited_note(rows, held, now, guessed)
            return {"status": ALL_LIMITED, "note": note} if note else {"status": NONE}
        left = signins.label_for(ws, current, signins.oauth_account(str(cdir)) or {})
        # Kept before the switch: one cut off part-way is not made again inside the gap.
        led["last"] = {"at": now, "from": current, "to": "", "by": seat or "core"}
        _keep(ws, led, now)
        refused, to, words, unsure = [], None, "", ""
        for row in tries:
            if signins.current_key(cdir) != current:
                break
            ok, words = switch(ws, cdir, row["key"], current)
            if ok is True:
                to = row
                break
            if signins.said_renewal(words):
                unsure = f"{unsure} {MAY_NOT_WORK.format(label=row['label'])}".strip()
            if signins.said_moved(words) or signins.current_key(cdir) != current:
                break
            if not signins.left_unchanged(ok, str(words)):
                # The folder may be part-way: the ledger keeps the try, and the card shows what is there.
                return {"status": UNCONFIRMED, "refused": len(refused), **({"note": unsure} if unsure else {})}
            if signins.said_locked(words):
                break  # every other account's copy is in the same Keychain, and each read waits as long
            if any(r["key"] == row["key"] and r["dead"] for r in signins.saved(ws, cdir, current)):
                refused.append(row["label"])
        if to is None:
            # Nothing changed here: a later limit may try again.
            led["last"] = last
            _keep(ws, led, now)
            gone = signins.current_key(cdir) != current or signins.said_moved(words)
            return {"status": MOVED if gone else NONE, "refused": len(refused), **({"note": unsure} if unsure else {})}
        led["last"]["to"] = to["key"]
        _keep(ws, led, now)
        moves()
        said = reset or (_when(float(reset_at), now) if reset_at else "")
        stays = signins.no_way_back(left, signins.workers_on(ws, cdir, current), left=True)
        kept = " ".join(w for w in (signins.said_left_unsaved(str(words)), stays) if w)
        told = tell(ws, owner_line(left, said, to["label"], refused, kept, unsure), now)
        return {"status": SWITCHED, "from": current, "to": to["key"], "refused": len(refused), "told": bool(told)}
