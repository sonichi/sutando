"""A card's typed input (a sign-in code, say) handed from the bridge to its agent outside the task file.

The task file is durable (archived, and read by the model when no card claims the task), so a value typed
into a card never goes in it. The bridge keeps the value in a one-time file of its own state dir, 0600 in a
0700 folder, and writes only that file's random reference in the task's `card_click`. The agent's card
`take`s it with the click it came with: claimed by an atomic rename, read once and removed. A value
nobody takes is removed after TTL_S by `sweep`, which the bridge runs at start, on each heartbeat and on
each click; it removes everything in the folder older than that, claimed or not, so a claim a crash left
behind goes too. Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path

DIR = "card-input"
TTL_S = 900.0
REF_RE = re.compile(r"[0-9a-f]{32}")
CLAIMED = ".taken-"         # <ref>.json.taken-<pid>: a value one taker holds while it reads it
_CLICK_KEYS = ("card_id", "action")


def _folder(state_dir) -> Path:
    d = Path(state_dir) / DIR
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _bound(click) -> dict:
    return {k: (click or {}).get(k) for k in _CLICK_KEYS}


def put(state_dir, values: dict, click: dict, now=None) -> str:
    """Keep `values` for one `take` with this same `click` ({card_id, action}); its reference."""
    d = _folder(state_dir)
    sweep(state_dir, now)
    ref = secrets.token_hex(16)
    fd = os.open(str(d / (ref + ".json")), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"at": time.time() if now is None else now, "click": _bound(click), "values": values}, f)
    return ref


def take(state_dir, ref, click: dict, now=None) -> dict:
    """The values kept under `ref` for this `click`, removed as they are read; {} for none, a stale one, one
    kept for another click, or a bad reference. A value is gone after its first take, whatever it gave."""
    if not isinstance(ref, str) or not REF_RE.fullmatch(ref):
        return {}
    path = Path(state_dir) / DIR / (ref + ".json")
    claimed = path.with_name(path.name + CLAIMED + str(os.getpid()))
    try:
        os.rename(path, claimed)        # atomic: of two takers only one gets the file
    except OSError:
        return {}
    try:
        data = json.loads(claimed.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    finally:
        try:
            claimed.unlink()
        except OSError:
            pass
    if not isinstance(data, dict) or data.get("click") != _bound(click):
        return {}
    fresh = (time.time() if now is None else now) - float(data.get("at") or 0) <= TTL_S
    values = data.get("values") if fresh else None
    return dict(values) if isinstance(values, dict) else {}


def sweep(state_dir, now=None) -> int:
    """Remove what nobody took within TTL_S, kept or claimed; how many. Never raises."""
    d = Path(state_dir) / DIR
    gone, cut = 0, (time.time() if now is None else now) - TTL_S
    try:
        found = list(d.iterdir()) if d.is_dir() else []
    except OSError:
        return 0
    for p in found:
        try:
            if p.lstat().st_mtime < cut:     # a rename keeps the time it was kept: a claim ages from then
                p.unlink()
                gone += 1
        except OSError:
            continue
    return gone
