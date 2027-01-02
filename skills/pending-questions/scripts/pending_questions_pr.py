"""Which pull request a question is about, and what GitHub says became of it.

Both the pull request (`--pr`) and that it asks to merge it (`--kind merge`) are what the question was sent
with, never read from its words or from a link in them.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime
from typing import Optional

READ_TIMEOUT_SEC = 15.0
REOPEN_SEC = 3600.0  # closed less long ago, it may be opened again, for example to start its checks


def about(kind: Optional[str] = None, pr: Optional[str] = None) -> dict:
    """{"pr": "owner/name#N", "merge": whether it asks to merge it}, or {}."""
    return {"pr": pr.casefold(), "merge": kind == "merge"} if pr else {}


def _view(pr: str, runner) -> str:
    repo, _, number = pr.partition("#")
    return runner(["gh", "pr", "view", number, "--repo", repo, "--json", "state,closedAt"],
                  capture_output=True, text=True, timeout=READ_TIMEOUT_SEC).stdout


def ended(pr: str, now: float, runner=subprocess.run) -> Optional[tuple]:
    """(when, what, whether that is final) the pull request was merged, or closed over `REOPEN_SEC` ago: epoch
    seconds and words for the owner. None otherwise, or when GitHub does not say. Raises OSError or TimeoutExpired
    when it cannot be asked."""
    out, number = _view(pr, runner), pr.partition("#")[2]
    try:
        got = json.loads(out)
        at = datetime.fromisoformat(got["closedAt"].replace("Z", "+00:00")).timestamp()
        if got["state"] == "MERGED":
            return at, f"#{number} is merged", True
        return (at, f"#{number} was closed without a merge", False) if now - at > REOPEN_SEC else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def is_open(pr: str, runner=subprocess.run) -> bool:
    """Whether GitHub says that the pull request is open. Raises as `ended` does."""
    try:
        return json.loads(_view(pr, runner))["state"] == "OPEN"
    except (ValueError, KeyError, TypeError):
        return False
