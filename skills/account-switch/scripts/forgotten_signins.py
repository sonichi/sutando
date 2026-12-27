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

Call under the store's lock. Stdlib and src/local_record.py only.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Optional

UNREAD = "my list of removed accounts ({file}) could not be read"
NOT_REMOVED = ("I can't read my record of the accounts you removed before ({file} in my workspace), so I didn't "
               "remove this one: writing a new record could bring those accounts back. It is still saved.")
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
        except OSError:
            pass  # the account is saved and listed, so no import consults its key
