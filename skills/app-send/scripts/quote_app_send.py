#!/usr/bin/env python3
"""The app-send playbook's only writer of its result: checks, quotes and publishes the owner's note.

The text an app sent, and the row it names, are untrusted: a `[file: ...]`, `[channel: ...]` or
`[dm-only]` in them would otherwise be acted on by the delivering bridge. The shared writer
(`src/trigger_result.py`) quotes the note, skips a repeat and publishes it.

Usage:
  quote_app_send.py check   --task-file <task>                 # prints `deliver` or `skip: <why>`
  quote_app_send.py publish --task-file <task> <result path>   # note on stdin
  quote_app_send.py skip    --task-file <task> <result path>   # publishes `[no-send]`

`check` exits 0 for `deliver`, 3 for `skip`. `publish` re-runs the check and publishes
`[no-send]` instead of the note when this `agent_trigger_id` was already delivered.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from trigger_result import quote, run_cli  # noqa: E402


def note_for(task_text: str, note: str) -> str:
    return quote(note.rstrip("\n")) + "\n"


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv, __doc__, "quote_app_send", note_for)


if __name__ == "__main__":
    raise SystemExit(main())
