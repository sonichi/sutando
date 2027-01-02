"""Which pull requests the owner was asked about, and when: one line per pull request and ask.

scripts/ask-owner.py writes it from its declared `--pr`; whoever needs to know whether the owner
has a card for a pull request reads it. A row has the `repo`, `pr` and `ts` of a review-asks.jsonl row, plus `ask_id`.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

from workspace_default import status_path

_REF = re.compile(r"(?:https://github\.com/)?([\w.-]+/[\w.-]+)(?:/pull/|#)(\d+)(?:[/?#].*)?")


def pr_ref(text: str) -> Tuple[str, int]:
    """("owner/repo" in lower case, number) of a full link or owner/repo#N; ValueError otherwise."""
    m = _REF.fullmatch((text or "").strip())
    if not m:
        raise ValueError(f"not a pull request: {text!r}; use its full link or owner/repo#N")
    return m[1].lower(), int(m[2])


def path(workspace) -> Path:
    return status_path("owner-asks.jsonl", Path(workspace))


def record(workspace, ask_id: Optional[str], refs, now: Optional[dt.datetime] = None) -> None:
    ts = (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    target = path(workspace)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = "".join(json.dumps({"repo": repo, "pr": number, "ts": ts, "ask_id": ask_id or ""}) + "\n"
                    for repo, number in refs)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(lines)


def read_rows(ledger: Path) -> List[dict]:
    """The rows of an ask ledger that name a pull request; a line that can't be read is left out."""
    try:
        lines = Path(ledger).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
            out.append({**row, "repo": str(row["repo"]).lower(), "pr": int(row["pr"]), "ts": str(row["ts"])})
        except (ValueError, KeyError, TypeError):
            continue
    return out
