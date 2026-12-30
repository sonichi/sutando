#!/usr/bin/env python3
"""The email playbook's only writer of its result: checks, quotes and publishes the owner's note.

Anything quoted from a mail is untrusted, and a `[file: ...]`, `[channel: ...]` or `[dm-only]`
in a subject would otherwise be acted on by the delivering bridge. The grammar's own inverse,
`result_markers.neutralize_markers`, does the quoting, and `result_publish` writes the file, so
a note cannot reach `results/` unquoted by following the playbook.

Usage:
  quote_mail.py check   --task-file <task>                 # prints `deliver` or `skip: <why>`
  quote_mail.py publish --task-file <task> <result path>   # note on stdin
  quote_mail.py skip    --task-file <task> <result path>   # publishes `[no-send]`

`check` exits 0 for `deliver`, 3 for `skip`. `publish` re-runs the check and publishes
`[no-send]` instead of the note when the mail was already delivered.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from local_task_protocol import parse_task_headers  # noqa: E402
from trigger_result import PUBLISHER, SKIP_BODY, delivered_before, publish, quote, run_cli, skip_reason, trigger_id  # noqa: E402,F401

NO_DISPLAY_NAME = ("The mail carries no sender display name, so I could not check it against "
                   "the address.")
_FROM_RE = re.compile(r"^Email from[ \t]+(.*?)[ \t]*$")
_NAMED_RE = re.compile(r"^(.*?)[ \t]*<[^<>\s]+>$")


def display_name(task_text: str) -> str | None:
    """The display name on the body's `Email from` line; None when it carries a bare address."""
    for line in parse_task_headers(task_text).body.split("\n"):
        m = _FROM_RE.match(line)
        if m:
            named = _NAMED_RE.match(m.group(1))
            name = named.group(1).strip().strip('"').strip() if named else ""
            return name or None
    return None


def note_for(task_text: str, note: str) -> str:
    """The note as published: quoted, with the missing display name stated, not skipped."""
    body = note.rstrip("\n")
    if display_name(task_text) is None and NO_DISPLAY_NAME not in body:
        body = f"{body}\n{NO_DISPLAY_NAME}"
    return quote(body) + "\n"


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv, __doc__, "quote_mail", note_for)


if __name__ == "__main__":
    raise SystemExit(main())
