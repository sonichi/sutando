#!/usr/bin/env python3
"""The saved sign-ins the owner removed, so a copy kept elsewhere does not bring one back.

`<workspace>/state/<store>-signins-forgotten.json` (0600): {"v": 1, "keys": {<store key>: <unix s>}}. A key is
the store's own 16 hex (a digest of the account's identity), so the file names no account and holds no
secret. `forget` adds the key before it removes anything; `import-desktop` skips a desktop copy whose
account is listed and counts it (`forgotten`); saving that account again on purpose (the sign-in in use,
an added one) takes the key out. Nothing else ever does: a key is kept for as long as its account stays
removed, because the copy that could bring it back may still be on this computer. The file grows by about
40 bytes per removed account (a thousand removals: about 40 kB), so it has no cap.

A file that exists but cannot be read is not the same as none, and is never written over: `read` answers
None, an import then adds nothing new (each copy left, to be tried again), and `forget` is refused with
nothing removed (`Unreadable`), since a fresh file would drop the earlier removals and let those accounts
back in. "Cannot be read" is the whole document or nothing: it must be exactly {"v": 1, "keys": {…}} with
every key 16 hex and every value a whole number of seconds, 0 or more. One entry that is not, another `v`,
or a field this version does not know makes the whole record unread; nothing is ever written back from a
part of it. (A later format changes `v`; this version then holds back rather than drop what it cannot keep.)

It stays so until the file is put right by hand: both answers name it by its path in the workspace
(`state/<store>-signins-forgotten.json`). Deleting it gives up the earlier removals.

Beside it, `<store>-signins-forgotten-who.json` (0600): {"v": 1, "who": {<store key>: [a, o, e, f…]}}, a short
hash each of the removed account's id, organisation id and email ("" for a part it did not have), then the
fingerprints of its sign-ins this store had seen. A desktop copy that names only part of an account (an email
alone) gets another key than the whole account does, so the key cannot tell it is the one removed; `could_be`
compares the parts, and what cannot be told apart is held, never added and never counted as removed. A copy
that holds one of those sign-ins is the removed account whatever it names (`was_removed`). It names no account
either. It is written before the key is recorded, and read whole or not at all, as the record is; when it
cannot be read the removal goes on without it, as one by a version that kept no parts, and it is left as it is. Saving an account again takes its own key off both
files and no other: an account removed while only its email was known stays on record.

Call under the store's lock. Stdlib and src/local_record.py only.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Optional

UNREAD = "my list of removed accounts ({file}) could not be read; please don't delete it"
NOT_REMOVED = ("I can't read my record of the accounts you removed before ({file} in my workspace), so I didn't "
               "remove this one: writing a new record could bring those accounts back. Please don't delete "
               "that file: it is my only record of what you removed. It is still saved.")
WHO_UNREAD = (" I couldn't read my note of whose the removed accounts were ({who} in my workspace), so I can't bring "
              "over the desktop app's sign-ins until that file is repaired. Please don't delete it. {file} is fine: please leave it, it is my "
              "record of what you removed.")
LIST_BROKEN = ("I can't read my list of the accounts you removed ({file} in my workspace). Until that file is repaired I "
               "can't remove an account or bring over the desktop app's sign-ins. Please don't delete it.")
WHO_BROKEN = ("I can't read my note of whose the removed accounts were ({who} in my workspace). Until that file is "
              "repaired I can't bring over new sign-ins from the desktop app. Please don't delete it.")
_KEY_RE = re.compile(r"[0-9a-f]{16}")


class Unreadable(OSError):
    """The record exists and cannot be read; it is left exactly as it is."""


def path_of(ws: Path, store: str) -> Path:
    return Path(ws) / "state" / f"{store}-signins-forgotten.json"


def named(path: Path) -> str:
    """The record as an answer names it: its path in the workspace."""
    return f"state/{Path(path).name}"


def unread(path: Path) -> str:
    return UNREAD.format(file=named(path))


def not_removed(path: Path) -> str:
    return NOT_REMOVED.format(file=named(path))


def who_unread(path: Path) -> str:
    return WHO_UNREAD.format(who=named(who_path(path)), file=named(path))


def card_words(ws: Path, store: str) -> str:
    """What the core's card says while the list of removals, or the note beside it, cannot be read; "" else."""
    path = path_of(ws, store)
    keys = read(path)
    if keys is None:
        return LIST_BROKEN.format(file=named(path))
    return WHO_BROKEN.format(who=named(who_path(path))) if keys and read_who(path) is None else ""


def _whole(n: object) -> bool:
    return isinstance(n, int) and not isinstance(n, bool) and n >= 0


def read(path: Path) -> Optional[dict]:
    """{key: when} of the removed accounts; {} when there is no file; None unless the whole document is as
    this version writes it (no entry is ever dropped or mended on the way in)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not (isinstance(data, dict) and set(data) == {"v", "keys"} and data["v"] == 1 and _whole(data["v"])
            and isinstance(data["keys"], dict)):
        return None
    keys = data["keys"]
    if not all(isinstance(k, str) and _KEY_RE.fullmatch(k) and _whole(v) for k, v in keys.items()):
        return None
    return dict(keys)


def _write(path: Path, keys: dict) -> None:
    from local_record import write_whole
    write_whole(Path(path), {"v": 1, "keys": dict(sorted(keys.items()))})
    Path(path).chmod(0o600)


def add(path: Path, key: str) -> None:
    """Record `key` as removed by the owner. OSError when it cannot be written; Unreadable, the file untouched,
    when the record there cannot be read."""
    keys = read(path)
    if keys is None:
        raise Unreadable(str(path))
    _write(path, {**keys, key: int(time.time())})


def clear(path: Path, key: str) -> None:
    """`key` is saved again on purpose: no longer removed. Best effort; an unreadable file is left as it is."""
    keys = read(path)
    if keys and key in keys:
        try:
            _write(path, {k: v for k, v in keys.items() if k != key})
            who = read_who(path)
            if who and key in who:
                _write_who(path, {k: v for k, v in who.items() if k != key})
        except OSError:
            pass  # the account is saved and listed, so no import consults its key


# ── whose each removed account was, for a copy that names only part of one ───────────────────────

_PARTS = ("accountUuid", "organizationUuid", "emailAddress")


def who_path(path: Path) -> Path:
    return Path(path).with_name(Path(path).name.replace("-forgotten.json", "-forgotten-who.json"))


def who_of(acct: object) -> list:
    """[account id, organisation id, email] of an `oauthAccount`, each hashed, "" for a part it lacks."""
    parts = [str(acct.get(k) or "").strip().lower() for k in _PARTS] if isinstance(acct, dict) else ["", "", ""]
    return [hashlib.sha256(p.encode("utf-8")).hexdigest()[:16] if p else "" for p in parts]


def read_who(path: Path) -> Optional[dict]:
    """{key: [a, o, e, f…]}; {} when there is no file; None unless the whole document is as this version writes it."""
    try:
        data = json.loads(who_path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not (isinstance(data, dict) and set(data) == {"v", "who"} and data["v"] == 1 and _whole(data["v"])
            and isinstance(data["who"], dict)):
        return None
    part = lambda x: isinstance(x, str) and (x == "" or _KEY_RE.fullmatch(x) is not None)  # noqa: E731
    if not all(isinstance(k, str) and _KEY_RE.fullmatch(k) and isinstance(v, list) and len(v) >= 3
               and all(part(x) for x in v) and all(v[3:]) for k, v in data["who"].items()):
        return None
    return dict(data["who"])


def _write_who(path: Path, who: dict) -> None:
    from local_record import write_whole
    write_whole(who_path(path), {"v": 1, "who": dict(sorted(who.items()))})
    who_path(path).chmod(0o600)


def note_who(path: Path, key: str, acct: object, fps: tuple = ()) -> bool:
    """Keep whose account `key` is and the fingerprints of its sign-ins, before it is recorded as removed.
    False, the file untouched, when what is there cannot be read. OSError when it cannot be written;
    Unreadable when the record itself cannot be read."""
    who = read_who(path)
    if read(path) is None:
        raise Unreadable(str(path))
    if who is None:
        return False
    _write_who(path, {**who, key: who_of(acct) + [f for f in fps if _KEY_RE.fullmatch(str(f))]})
    return True


def was_removed(who: Optional[dict], removed: Optional[dict], fp: str) -> bool:
    """Whether `fp` is a sign-in this store had for an account that is removed now."""
    return any(fp in who[key][3:] for key in removed or {} if key in (who or {}))


def whole(acct: object) -> bool:
    """Whether `acct` names a whole account: its id, its organisation's id and its email."""
    return all(who_of(acct))


def removed_whole(who: Optional[dict], key: str) -> bool:
    """Whether the removed account `key` was recorded as a whole account."""
    return bool(who) and all((who.get(key) or [""])[:3])


SAME, HELD = "same", "held"


def could_be(who: dict, removed: dict, acct: object, part_keys: tuple = (), sure: bool = True) -> str:
    """What a copy naming `acct`, whose own key is not a removed whole account, is to the removed ones.
    SAME: its account id and organisation id are both those of a removed account, whatever its email says
    (another spelling, a changed address). HELD: it cannot be told from one, so it is neither added nor
    counted as removed. "": neither. The ids decide whenever both sides name both: two accounts whose ids
    differ are two accounts, on the same email too. The email is compared only when a side names part.
    HELD: a copy and a removed account that agree on every part both name, when either names only part;
    a part copy while a removed key has no parts on record (one from before they were kept); a whole copy
    one of whose part forms (`part_keys`) is a removed key. Not `sure`: nobody confirmed `acct`, and the
    desktop's kept identity can name another organisation or person on the same email, so on a removed
    account's email the ids do not clear it."""
    mine = who_of(acct)
    held = (not all(mine) and any(key not in who for key in removed)) or \
        (all(mine) and any(key in removed for key in part_keys))
    for key in removed:
        theirs = who.get(key)
        if not theirs:
            continue
        held = held or (not sure and bool(mine[2]) and mine[2] == theirs[2])
        if mine[0] and mine[1] and theirs[0] and theirs[1]:
            if mine[:2] == theirs[:2]:
                return SAME
            continue
        both = [(a, b) for a, b in zip(mine, theirs) if a and b]
        held = held or (bool(both) and all(a == b for a, b in both))
    return HELD if held else ""
