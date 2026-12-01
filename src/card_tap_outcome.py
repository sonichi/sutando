"""A card tap the task watcher ran in the core's place, recorded so it never runs twice.

While the core cannot answer, the watcher acts on the owner's tap itself (switch_card_intercept.tap). It
claims the tap here before it runs the card's handler and records the handler's answer once it has it.
Whoever reaches the same task later (a retry of the watcher, or the core once it is back) answers from
this record and runs nothing: the recorded answer, or, for a claim whose outcome was never recorded (a
handler that timed out, crashed or printed nothing it could read), that the outcome is unconfirmed. Only
the claim's own run (its nonce in CLAIM_ENV) is let through by the handler.

One JSON file per task under <workspace>/state/card-taps/, written whole. A file that exists but cannot
be read counts as a claim with no outcome. Standard library plus local_record.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Optional

DIR = ("state", "card-taps")
CLAIM_ENV = "SUTANDO_CARD_TAP_CLAIM"
KEEP_S = 14 * 86400
STARTED, DONE = "started", "done"
UNCONFIRMED = ("I started acting on that tap but couldn't confirm how it ended, so I won't run it again. "
               "Ask me for the account card to see where things stand now.")
_TASK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,199}")


def _path(workspace, task: str) -> Path:
    if not _TASK_RE.fullmatch(task or ""):
        raise ValueError("not a task id")
    return Path(workspace).joinpath(*DIR, task + ".json")


def read(workspace, task: str) -> dict:
    """The task's record: {} when the watcher never claimed it; a claim with no outcome when unreadable."""
    try:
        path = _path(workspace, task)
    except ValueError:
        return {}
    if not path.exists():
        return {}
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": STARTED}
    return rec if isinstance(rec, dict) and rec.get("state") else {"state": STARTED}


def answer(rec: dict) -> str:
    """What the owner is told for a recorded tap."""
    line = rec.get("line") if rec.get("state") == DONE else None
    return line if isinstance(line, str) and line.strip() else UNCONFIRMED


def claim(workspace, task: str, now: Optional[float] = None) -> Optional[str]:
    """Claim the tap before its handler runs: the claim's nonce, or None when it was not written (one
    already exists, or the write failed), so the handler must not run."""
    from local_record import create_text_whole
    nonce = secrets.token_hex(16)
    now = time.time() if now is None else now
    try:
        path = _path(workspace, task)
        _prune(path.parent, now)
        create_text_whole(path, json.dumps({"state": STARTED, "claim": nonce, "at": now}))
    except (OSError, ValueError):
        return None
    return nonce


def finish(workspace, task: str, nonce: str, line: str) -> bool:
    """Record the handler's answer under the claim `nonce`; False when it was not kept."""
    from local_record import write_whole
    try:
        path = _path(workspace, task)
        if read(workspace, task).get("claim") != nonce:
            return False
        write_whole(path, {"state": DONE, "claim": nonce, "line": line, "at": time.time()})
    except (OSError, ValueError):
        return False
    return True


def release(workspace, task: str, nonce: str) -> None:
    """Drop a claim whose handler never started, so the core may take the tap."""
    try:
        path = _path(workspace, task)
        if read(workspace, task).get("claim") == nonce:
            path.unlink()
    except (OSError, ValueError):
        pass


def owned_elsewhere(workspace, task: str) -> Optional[str]:
    """For a card's handler: the answer to give, without acting, when the watcher already claimed this
    tap and this run is not that claim's own; None when the handler may act."""
    rec = read(workspace, task)
    if not rec or (rec.get("claim") and os.environ.get(CLAIM_ENV) == rec.get("claim")):
        return None
    return answer(rec)


def _prune(folder: Path, now: float) -> None:
    try:
        for p in folder.glob("*.json"):
            if now - p.stat().st_mtime > KEEP_S:
                p.unlink(missing_ok=True)
    except OSError:
        pass
