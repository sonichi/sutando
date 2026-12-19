#!/usr/bin/env python3
"""The record of the Claude sign-in moves this skill made, and the account a session is meant to be on now.

One writer, `record`, called by the one switch (`claude_signins._switch`) once the folder holds the new
account. One reader, `expected`, for a session's monitor (through `account_card.py session-account`).

    <workspace>/state/claude-signin-moves.json
    {"v": 1, "folders": {<folder key>: {"to": <account key, 16 hex>, "at": <epoch s>, "by": "tap"|"auto"}}}

The folder key is 16 hex of the folder's resolved path. Identifiers only: no address, label or token.
At most MAX_FOLDERS entries, the newest kept; the file is replaced whole under its lock. A write that
fails leaves the switch made and no record, so a session that then asks is shown to the owner.

A record is honoured while its folder still holds that account, no later change of the folder's
sign-in has been observed (core_limit_hold's switch record), and for HONOUR_S after the move: a seat
asks on its next request, which for an idle seat can be days later (a weekend). A lookup that finds the
folder on another account, or changed since, voids the record. This is trusted local state checked
against the folder's current identity, not proof of who made a switch: a move away and back that no
monitor observed in between leaves the record matching.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

_REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [] if str(_REPO / "src") in sys.path else [str(_REPO / "src")]

FILE = ("state", "claude-signin-moves.json")
LOCK = ("state", "claude-signin-moves.lock")
MAX_FOLDERS = 16
HONOUR_S = 7 * 24 * 3600.0
# A record stamped this far ahead of now is a clock change, not a move.
SKEW_S = 300.0
# The monitors see this skill's own move within a tick; a change seen later than this is another one.
OBSERVED_S = 600.0
MAX_BYTES = 16384
TAP, AUTO = "tap", "auto"
_KEY = re.compile(r"[0-9a-f]{16}")


def folder_key(folder) -> str:
    return hashlib.sha256(os.path.realpath(str(folder)).encode("utf-8")).hexdigest()[:16]


def _entry(v) -> Optional[dict]:
    if not isinstance(v, dict) or not _KEY.fullmatch(str(v.get("to") or "")) or v.get("by") not in (TAP, AUTO):
        return None
    at = v.get("at")
    if isinstance(at, bool) or not isinstance(at, (int, float)) or at <= 0:
        return None
    return {"to": v["to"], "at": int(at), "by": v["by"]}


def read(ws: Path) -> dict:
    """{folder key: entry} of the well-formed entries; {} when absent or unreadable."""
    try:
        with open(Path(ws).joinpath(*FILE), "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
        data = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_BYTES else None
    except (OSError, ValueError):
        return {}
    got = data.get("folders") if isinstance(data, dict) and data.get("v") == 1 else None
    if not isinstance(got, dict):
        return {}
    return {k: e for k, e in ((k, _entry(v)) for k, v in got.items() if _KEY.fullmatch(str(k))) if e}


def record(ws: Path, folder, to: str, by: str, now: Optional[float] = None) -> bool:
    """Keep that this skill moved `folder` to account `to`. True when written; never raises."""
    from file_lock import locked_file
    from local_record import write_whole
    entry = _entry({"to": to, "by": by, "at": time.time() if now is None else now})
    if entry is None or not folder:
        return False
    try:
        with locked_file(Path(ws).joinpath(*LOCK), create_mode=0o600):
            folders = {**read(ws), folder_key(folder): entry}
            kept = sorted(folders.items(), key=lambda kv: kv[1]["at"])[-MAX_FOLDERS:]
            write_whole(Path(ws).joinpath(*FILE), {"v": 1, "folders": dict(kept)})
        return True
    except (OSError, ValueError, TypeError):
        return False


def void(ws: Path, folder) -> bool:
    """Drop `folder`'s record: its account is no longer the one this skill moved it to."""
    from file_lock import locked_file
    from local_record import write_whole
    try:
        with locked_file(Path(ws).joinpath(*LOCK), create_mode=0o600):
            folders = read(ws)
            if folders.pop(folder_key(folder), None) is None:
                return False
            write_whole(Path(ws).joinpath(*FILE), {"v": 1, "folders": folders})
        return True
    except (OSError, ValueError, TypeError):
        return False


def expected(ws: Path, folder, now: Optional[float] = None) -> dict:
    """The account a session signing in from `folder` is meant to be on now:
    {"status": "expected", "email", "label", "by", "at", "ref"}, else {"status": "none", "why"}.
    `email` and `label` are the saved entry's, read now; the record holds neither."""
    import claude_signins as signins
    from claude_account import account_digest, oauth_account
    now = time.time() if now is None else now
    if not folder:
        return {"status": "none", "why": "no-folder"}
    fk = folder_key(folder)
    rec = read(ws).get(fk)
    if rec is None:
        return {"status": "none", "why": "no-record"}
    if not (-SKEW_S <= now - rec["at"] <= HONOUR_S):
        return {"status": "none", "why": "stale"}
    if account_digest(oauth_account(str(folder))) != rec["to"]:
        void(ws, folder)
        return {"status": "none", "why": "moved"}
    import core_limit_hold as clh
    change = clh.last_signin_change(Path(ws), folder) or {}
    since = change.get("since")
    if isinstance(since, (int, float)) and not isinstance(since, bool) and since > rec["at"] + OBSERVED_S:
        void(ws, folder)
        return {"status": "none", "why": "changed-since"}
    entry = signins._index(Path(ws)).get(rec["to"]) or {}
    email = str((entry.get("account") or {}).get("emailAddress") or "").strip()
    if "@" not in email:
        return {"status": "none", "why": "unsaved"}
    return {"status": "expected", "email": email, "label": entry.get("label") or email, "by": rec["by"],
            "at": rec["at"], "ref": f"{fk}:{rec['to']}:{rec['at']}"}
