#!/usr/bin/env python3
"""The saved sign-ins the owner removed, so a copy kept elsewhere does not bring one back.

`<workspace>/state/<store>-signins-forgotten.json` (0600): {"v": 1, "keys": {<store key>: <unix s>}}. A key is
the store's own 16 hex (a digest of the account's identity), so the file names no account and holds no
secret. `forget` adds the key before it removes anything; `import-desktop` skips a desktop copy whose
account is listed and counts it (`forgotten`); saving that account again on purpose (the sign-in in use,
an added one) takes the key out. The newest KEPT keys are kept.

A file that exists but cannot be read is not the same as none: `read` answers None, and an import then
adds nothing new (each copy left, to be tried again) rather than risk bringing a removed account back.
Nothing is ever deleted on its account. The next `forget` or save writes the file afresh.

Call under the store's lock. Stdlib and src/local_record.py only.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Optional

KEPT = 200
UNREAD = "my list of removed accounts could not be read"
_KEY_RE = re.compile(r"[0-9a-f]{16}")


def path_of(ws: Path, store: str) -> Path:
    return Path(ws) / "state" / f"{store}-signins-forgotten.json"


def read(path: Path) -> Optional[dict]:
    """{key: when} of the removed accounts; {} when there is no file, None when it cannot be read."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    keys = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(keys, dict):
        return None
    return {k: v for k, v in keys.items() if _KEY_RE.fullmatch(str(k)) and isinstance(v, int) and not isinstance(v, bool)}


def _write(path: Path, keys: dict) -> None:
    from local_record import write_whole
    newest = sorted(keys.items(), key=lambda kv: (kv[1], kv[0]))[-KEPT:]
    write_whole(Path(path), {"v": 1, "keys": dict(newest)})
    Path(path).chmod(0o600)


def add(path: Path, key: str) -> None:
    """Record `key` as removed by the owner; an unreadable file is started afresh. OSError when it cannot be written."""
    _write(path, {**(read(path) or {}), key: int(time.time())})


def clear(path: Path, key: str) -> None:
    """`key` is saved again on purpose: no longer removed. Best effort; an unreadable file is left as it is."""
    keys = read(path)
    if keys and key in keys:
        try:
            _write(path, {k: v for k, v in keys.items() if k != key})
        except OSError:
            pass  # the account is saved and listed, so no import consults its key
