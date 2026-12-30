#!/usr/bin/env python3
"""The record of the Claude sign-in moves this skill made, the account a session is meant to be on now, and
the account pairs the owner let a session be copied between.

Writers, each under the file's one lock and replacing it whole: `record`, called by the one switch
(`claude_signins._switch`) once the folder holds the new account; `void`; and `approve_pair`, called for the
owner's "Continue, and don't ask again" on a session-account card and, through `approve_move`, by a switch
the owner confirmed on a card that said so (`account_card.consent`; never an automatic one). One reader, `expected`, for a
session's monitor (through `account_card.py session-account`).

    <workspace>/state/claude-signin-moves.json
    {"v": 1, "folders": {<folder key>: {"to": <account key, 16 hex>, "at": <epoch s>, "by": "tap"|"auto",
                         "from": <the account left, 16 hex>,
                         "confirmed": true when the owner pressed Switch on the card that said sessions continue}},
     "pairs": [{"start": <"Started as" text>, "dest": <address>, "org": <organisation as drawn, "" for
                none>, "at": <epoch s>, "exact": true when an address alone, on either side, is
                the personal account}]}

The file is at most MAX_BYTES, the same budget its reader enforces. A write keeps every move record and the
newest pairs that fit, dropping pairs oldest first, and is made only once its bytes read back as written.

A pair is the owner's consent to copy a session from one account to another account in one organisation,
exactly as Claude Code's screen names them: the switch that moved the folder knows neither the session's
start account nor the organisation text that screen shows, so the first time a pair is seen it is asked.
At most MAX_PAIRS pairs, the newest kept.

A switch the owner confirmed (`confirmed`: they pressed Switch on the card that said the sessions continue) is itself the consent for the sessions that were on the account it
left: `covers` says whether a screen (its "Started as" and "Logged in as" addresses, and the organisation it
draws after the login if any) belongs to that switch, however the organisation is worded or left out. It
needs the account left (`from`, its key), which the switch knows and the screen only names; its address and
organisation are read from the saved sign-ins when asked, so an account that was not saved asks.

The folder key is 16 hex of the folder's resolved path. Identifiers only: no label or token.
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
MAX_PAIRS = 32
PAIR_TEXT_MAX = 254
_TEXT = re.compile(r"[^\x00-\x1f\x7f]{0,%d}" % PAIR_TEXT_MAX)
TAP, AUTO = "tap", "auto"
_KEY = re.compile(r"[0-9a-f]{16}")
_ORG_TEXT = re.compile(r"[^\x00-\x1f\x7f]{0,120}")


def folder_key(folder) -> str:
    return hashlib.sha256(os.path.realpath(str(folder)).encode("utf-8")).hexdigest()[:16]


def _entry(v) -> Optional[dict]:
    if not isinstance(v, dict) or not _KEY.fullmatch(str(v.get("to") or "")) or v.get("by") not in (TAP, AUTO):
        return None
    at = v.get("at")
    if isinstance(at, bool) or not isinstance(at, (int, float)) or at <= 0:
        return None
    out = {"to": v["to"], "at": int(at), "by": v["by"]}
    left = v.get("from")
    if isinstance(left, str) and _KEY.fullmatch(left):
        out["from"] = left
    if v.get("confirmed") is True and v["by"] == TAP:
        out["confirmed"] = True
    return out


def _parse(raw: Optional[bytes]) -> Optional[dict]:
    """The file's object from its bytes; None when absent, over MAX_BYTES, unreadable or of another version.
    The one reading rule: the writer checks what it is about to write through it too."""
    if raw is None or len(raw) > MAX_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("v") == 1 else None


def _load(ws: Path) -> Optional[dict]:
    try:
        with open(Path(ws).joinpath(*FILE), "rb") as fh:
            return _parse(fh.read(MAX_BYTES + 1))
    except OSError:
        return None


def _folders(data: Optional[dict]) -> dict:
    got = (data or {}).get("folders")
    if not isinstance(got, dict):
        return {}
    return {k: e for k, e in ((k, _entry(v)) for k, v in got.items() if _KEY.fullmatch(str(k))) if e}


def read(ws: Path) -> dict:
    """{folder key: entry} of the well-formed entries; {} when absent or unreadable."""
    return _folders(_load(ws))


def _pair(start, dest, org) -> Optional[tuple]:
    """(start, address, organisation) as compared: the address without case, the rest exactly."""
    vals = [v.strip() if isinstance(v, str) else None for v in (start, dest, org)]
    if any(v is None or not _TEXT.fullmatch(v) for v in vals) or not vals[0] or "@" not in vals[1]:
        return None
    return vals[0], vals[1].lower(), vals[2]


def pairs(ws: Path) -> list:
    """The owner's approved pairs, well-formed ones only; [] when the file is absent or unreadable."""
    return _pairs(_load(ws))


def _pairs(data: Optional[dict]) -> list:
    got = (data or {}).get("pairs")
    out = []
    for p in got if isinstance(got, list) else []:
        key = _pair(p.get("start"), p.get("dest"), p.get("org")) if isinstance(p, dict) else None
        at = p.get("at") if isinstance(p, dict) else None
        if key and isinstance(at, (int, float)) and not isinstance(at, bool):
            out.append({"start": key[0], "dest": key[1], "org": key[2], "at": int(at),
                        **({"exact": True} if p.get("exact") is True else {})})
    return out[-MAX_PAIRS:]


def approved(ws: Path, start, dest, org) -> bool:
    """Whether the owner approved copying a session started on `start` to `dest` in `org` ("" for none)."""
    key = _pair(start, dest, org)
    return key is not None and any((p["start"], p["dest"], p["org"]) == key and _tells_both(p) for p in pairs(ws))


def _tells_both(pair: dict) -> bool:
    """Whether `pair` says which two accounts it is about: both organisations are named, or it was saved `exact`.
    Earlier versions also saved an address alone when its organisation was not known, so theirs is asked again."""
    return pair.get("exact") is True or (pair["start"].endswith(")") and bool(pair["org"]))


def _write(ws: Path, folders: dict, kept_pairs: list, keep: Optional[dict] = None) -> None:
    """Replace the file with `folders` and as many of the newest `kept_pairs` as fit MAX_BYTES, the budget
    the reader enforces: pairs go oldest first, a move record never, and `keep` (the pair being approved)
    never. Written only once the bytes read back through the reader's own rule as exactly this; raises
    ValueError, the file untouched, when they would not."""
    from local_record import write_text_whole
    kept = list(kept_pairs[-MAX_PAIRS:])
    while True:
        text = json.dumps({"v": 1, "folders": folders, "pairs": kept}, ensure_ascii=False, indent=1)
        data = _parse(text.encode("utf-8"))
        if data is not None:
            break
        if not kept or kept[0] is keep:
            raise ValueError("over the record's budget")
        kept.pop(0)
    if _folders(data) != folders or _pairs(data) != kept:
        raise ValueError("the record would not read back as written")
    write_text_whole(Path(ws).joinpath(*FILE), text)


def approve_pair(ws: Path, start, dest, org, now: Optional[float] = None) -> bool:
    """Keep the owner's consent for this pair. True when written; never raises."""
    from file_lock import locked_file
    key = _pair(start, dest, org)
    if key is None:
        return False
    try:
        with locked_file(Path(ws).joinpath(*LOCK), create_mode=0o600):
            kept = [p for p in pairs(ws) if (p["start"], p["dest"], p["org"]) != key]
            new = {"start": key[0], "dest": key[1], "org": key[2], "at": int(time.time() if now is None else now),
                   "exact": True}
            kept.append(new)
            _write(ws, read(ws), kept, keep=new)
        return True
    except (OSError, ValueError, TypeError):
        return False


def move_pairs(before: Optional[dict], after: Optional[dict]) -> list:
    """The (start, dest, org) a screen draws for a session started on `before` and continued on `after`
    (their `oauthAccount` identities): the start as the address with its organisation in parentheses, or the
    address alone for the personal one, never both: each is another account; the destination address and its
    organisation name ("" for none, and for the personal "<address>'s Organization", which the screen leaves
    out). [] when either has no address or they are the same account."""
    def parts(acct):
        email = str((acct or {}).get("emailAddress") or "").strip()
        org = str((acct or {}).get("organizationName") or "").strip()
        return email, org
    (was, was_org), (to, org) = parts(before), parts(after)
    org = "" if org.lower() == f"{to}'s organization".lower() else org
    was_org = "" if was_org.lower() == f"{was}'s organization".lower() else was_org
    if "@" not in was or "@" not in to or (was.lower(), was_org) == (to.lower(), org):
        return []
    return [(f"{was} ({was_org})" if was_org else was, to, org)]


def why_alike(before: Optional[dict], after: Optional[dict]) -> tuple:
    """(what the record says of two accounts `move_pairs` draws no pair for, the organisation named for `after`,
    "" for none or the personal one)."""
    (was, was_org), (to, org) = ((str((acct or {}).get("emailAddress") or "").strip(),
                                  str((acct or {}).get("organizationName") or "").strip()) for acct in (before, after))
    named = "" if org.lower() == f"{to}'s organization".lower() else org
    if "@" not in was or "@" not in to:
        return "I don't have an email address on record for both, so I can't say how they differ.", named
    same = "They have the same email address, "
    if was_org and org:
        return f"{same}and their organizations have the same name, so I can't say how they differ.", named
    if not was_org and not org:
        return f"{same}and neither has an organization on record, so I can't say how they differ.", named
    return f"{same}and {'the one you picked' if was_org else 'the one in use now'} has no organization on record.", named


def orgs_known(before: Optional[dict], after: Optional[dict]) -> bool:
    """Whether both accounts' organisations are on record; without one, a pair does not say which account it is."""
    return all(str((acct or {}).get("organizationName") or "").strip() for acct in (before, after))


def approve_move(ws: Path, read, before: Optional[dict], after: Optional[dict], now: Optional[float] = None) -> int:
    """Keep the owner's consent for `read`, the pairs the words the owner confirmed were built from, and only
    while they are exactly what the switch will draw (`move_pairs`); the count kept. Never raises."""
    if not orgs_known(before, after):
        return 0  # the owner is asked each time
    pairs = [tuple(p) for p in read]
    return sum(approve_pair(ws, *pair, now=now) for pair in pairs) if pairs == move_pairs(before, after) else 0


def record(ws: Path, folder, to: str, by: str, now: Optional[float] = None, left: Optional[dict] = None,
           confirmed: bool = False) -> bool:
    """Keep that this skill moved `folder` to account `to`. `left`: the account it left, {"key", "email",
    "org"}; only its key is kept. `confirmed`: the owner pressed Switch on the card that said the sessions continue on the new account
    (only a tap can be); `covers` honours nothing else. True when written; never raises."""
    from file_lock import locked_file
    extra = {"from": left.get("key")} if isinstance(left, dict) else {}
    entry = _entry({"to": to, "by": by, "at": time.time() if now is None else now, **extra,
                    **({"confirmed": True} if confirmed else {})})
    if entry is None or not folder:
        return False
    try:
        with locked_file(Path(ws).joinpath(*LOCK), create_mode=0o600):
            folders = {**read(ws), folder_key(folder): entry}
            kept = sorted(folders.items(), key=lambda kv: kv[1]["at"])[-MAX_FOLDERS:]
            _write(ws, dict(kept), pairs(ws))
        return True
    except (OSError, ValueError, TypeError):
        return False


def void(ws: Path, folder) -> bool:
    """Drop `folder`'s record: its account is no longer the one this skill moved it to."""
    from file_lock import locked_file
    try:
        with locked_file(Path(ws).joinpath(*LOCK), create_mode=0o600):
            folders = read(ws)
            if folders.pop(folder_key(folder), None) is None:
                return False
            _write(ws, folders, pairs(ws))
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
    out = {"status": "expected", "email": email, "label": entry.get("label") or email, "by": rec["by"],
           "at": rec["at"], "ref": f"{fk}:{rec['to']}:{rec['at']}",
           "org": str((entry.get("account") or {}).get("organizationName") or "").strip()}
    left = signins._index(Path(ws)).get(rec.get("from") or "") or {}
    left_email = str((left.get("account") or {}).get("emailAddress") or "").strip().lower()
    if "@" in left_email:
        out.update({"from_email": left_email, "from_org": str((left.get("account") or {}).get("organizationName") or "").strip()})
    out["confirmed"] = rec.get("confirmed") is True
    return out


def _address(text) -> str:
    """The address a screen's account text starts with ("a@b.c" or "a@b.c (Org)"), without case."""
    return str(text or "").strip().split(" (", 1)[0].strip().lower()


def _same_org(drawn: str, own) -> bool:
    """Whether an organisation a screen draws is `own` (the account's saved one), in any case, the personal
    "<address>'s Organization" included; one address can sit in several organisations, so a different name
    is another account and an unknown own organisation matches none."""
    own = str(own or "").strip()
    return bool(own) and drawn.strip().lower() == own.lower()


def _org_ok(drawn: str, email, own) -> bool:
    """Whether the organisation a screen draws beside `email` (none: "") is that account's own (`own`, the saved
    one). Recorded screens draw a team's name and none for a personal account, so none drawn is the personal
    account only; a team, or an organisation not saved, with none drawn is not covered, nor is any drawn
    name that is not the saved one."""
    own = str(own or "").strip()
    if drawn:
        return _same_org(drawn, own)
    return own.lower() == f"{str(email or '').strip().lower()}'s organization"


def covers(got: dict, start, dest, org) -> bool:
    """Whether the switch `got` (from `expected`) is one the owner confirmed and a screen belongs to it:
    the login is the account moved to (its address and organisation, `_org_ok`), and, on a first screen,
    `start` ("Started as" text, None for a second screen) is the account left (its address and organisation,
    the same way: one address can sit in several organisations, and each is another account). The
    organisation text is a check, never a key. Other accounts, and any switch the owner did not confirm, are
    not covered."""
    if got.get("status") != "expected" or got.get("by") != TAP or got.get("confirmed") is not True or not got.get("email"):
        return False
    if _address(dest) != str(got["email"]).strip().lower():
        return False
    if not _org_ok(str(org or "").strip(), got["email"], got.get("org")):
        return False
    if start is None:
        return True
    from delivery.session_account_gate import account_text
    left, line = got.get("from_email"), account_text(start)
    if not left or line is None or line[0].lower() != left:
        return False  # a start line cut, wrapped or followed by text is unreadable, not "no organisation"
    return _org_ok(line[1], left, got.get("from_org"))
