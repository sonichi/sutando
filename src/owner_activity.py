"""Atomic publication of the owner's most recent messaging activity.

The direct-message adapters all update one provider-neutral workspace record.
This module owns its schema, summary bound, redaction and collision-safe
publication; an adapter supplies only the resolved destination and its
provider-specific logger.

  owner_activity.py clear-summary   once per workspace: empty the summary an earlier version wrote
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

from vault_set_grammar import redact_vault_commands
from workspace_default import resolve_workspace

RECORD = "last-owner-activity.json"


def write_owner_activity(
    path: Path,
    channel: str,
    summary: str,
    channel_id=None,
    *,
    on_error: Optional[Callable[[Exception], None]] = None,
) -> bool:
    """Publish one ``last-owner-activity.json`` record atomically.

    The per-invocation PID + UUID staging name is unique across processes and
    threads. Publication is best-effort: failures are reported through
    ``on_error`` and returned as ``False`` instead of interrupting message
    intake.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ts": int(time.time()),
            "channel": channel,
            "summary": redact_vault_commands(summary)[:80],
        }
        if channel_id:
            payload["channel_id"] = str(channel_id)
        _publish(path, payload)
        return True
    except Exception as exc:
        if on_error is not None:
            try:
                on_error(exc)
            except Exception:
                pass
        return False


def _publish(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(f".json.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, path)


def clear_summary_once(workspace: Path) -> None:
    """Empty the summary an earlier version may have written, once per workspace; every other field stays.
    A record that cannot be read as one, and a half-written copy, is removed: it may hold the same text."""
    state = Path(workspace) / "state"
    marker = state / "owner-activity-summary-cleared"
    if marker.exists():
        return
    for path in (state / RECORD, Path(workspace) / RECORD):
        for half in path.parent.glob(f"{RECORD}.*tmp"):
            half.unlink(missing_ok=True)
        if not path.exists():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            record = None
        if isinstance(record, dict):
            _publish(path, {**record, "summary": ""})
        else:
            path.unlink(missing_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    marker.touch()


def main(argv: "list[str]") -> int:
    if argv != ["clear-summary"]:
        print("usage: owner_activity.py clear-summary", file=sys.stderr)
        return 2
    try:
        clear_summary_once(Path(resolve_workspace()))
    except OSError as exc:
        print(f"owner-activity: summary not cleared ({type(exc).__name__}); the next start tries again", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
