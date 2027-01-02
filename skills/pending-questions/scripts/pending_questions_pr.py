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


def about(question: str, kind: Optional[str] = None, pr: Optional[str] = None, choices=(),
          context: Optional[str] = None) -> dict:
    """{"pr": "owner/name#N", "asks": the question's words, "context": those of its context, "choices": what the
    owner may pick, "merge": whether it asks to merge it} or {}. Two with the same five ask the same, in one room."""
    if not pr:
        return {}
    return {"pr": pr.casefold(), "asks": _words(question), "context": _words(context or ""),
            "choices": [_plain(c) for c in choices], "merge": kind == "merge"}


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


def _words(text: str) -> str:
    """The same for two that differ only in case, spacing, backticks, or a question mark or full stop at the end."""
    plain = _plain(text.replace("`", ""))
    return plain[:-1] if plain.endswith(("?", ".")) else plain


def ended(pr: str, now: float, runner=subprocess.run) -> Optional[tuple]:
    """(when, what) the pull request was merged, or closed over `REOPEN_SEC` ago: epoch seconds and words for the
    owner. None otherwise, or when GitHub does not say. Raises OSError or TimeoutExpired when it cannot be asked."""
    repo, _, number = pr.partition("#")
    done = runner(["gh", "pr", "view", number, "--repo", repo, "--json", "state,closedAt"],
                  capture_output=True, text=True, timeout=READ_TIMEOUT_SEC)
    try:
        got = json.loads(done.stdout)
        at = datetime.fromisoformat(got["closedAt"].replace("Z", "+00:00")).timestamp()
        if got["state"] == "MERGED":
            return at, f"#{number} is merged"
        return (at, f"#{number} was closed without a merge") if now - at > REOPEN_SEC else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
